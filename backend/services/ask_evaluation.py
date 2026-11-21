"""
services/ask_evaluation.py
--------------------------
Librarian-only AI evaluation of Ask answers (DeepEval + a Groq judge).

DeepEval is imported lazily inside the evaluation path so a broken/incomplete
install can never break Ask or app startup. Telemetry and dotenv autoloading
are disabled before that import. Judge prompts, answers, excerpts and reasons
are never logged and never returned; only reason codes, lengths, call counts
and token counts are logged.

Nothing here is persisted except the scores-only AskEvaluation rows written by
the route after a successful evaluation. The evaluated text lives only in the
bounded in-memory eval store (15 minutes, 200 entries).
"""
import asyncio
import logging
import os
import re
import secrets
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timezone

# Must be set BEFORE deepeval is imported. They are set repeatedly here (and
# the import stays inside _load_deepeval) so an early import elsewhere cannot
# re-enable telemetry. CONFIDENT_API_KEY is intentionally never set.
os.environ["DEEPEVAL_TELEMETRY_OPT_OUT"] = "1"
os.environ["DEEPEVAL_TELEMETRY_ENABLED"] = "false"
os.environ["ERROR_REPORTING"] = "false"
os.environ["DEEPEVAL_DISABLE_DOTENV"] = "1"
os.environ["CONFIDENT_TRACING_ENABLED"] = "false"

from config import (  # noqa: E402
    ASK_EVAL_DEBUG_REASONS,
    ASK_EVAL_DEBUG_REASONS_FILE,
    ASK_EVAL_ENABLED,
    ASK_EVAL_MAX_ENTRIES,
    ASK_EVAL_RATE_LIMIT_SECONDS,
    ASK_EVAL_TIMEOUT_SECONDS,
    ASK_EVAL_TPM_BUDGET,
    ASK_EVAL_TTL_SECONDS,
    GROQ_API_KEY,
    LLM_MODEL,
)
from services.repository_qa import (  # noqa: E402
    RepositoryQAError,
    RepositoryQARateLimited,
    RepositoryQATimeout,
    RepositoryQAUnavailable,
    _is_groq_error,
    _provider_exception,
)

logger = logging.getLogger(__name__)

EVAL_STATUS = "evaluated"
EVAL_PARTIAL_STATUS = "partial"
JUDGE_LABEL = "AI-judged"
_METRIC_NAMES = ("faithfulness", "answer_relevancy")
_CITATION_MARKER_RE = re.compile(r"\[\d+\]")


class AskEvaluationError(RepositoryQAError):
    status_code = 500
    reason = "internal_error"
    retryable = True

    def __init__(self, message=None, retry_after_seconds=None, retryable=None):
        super().__init__(
            message=message,
            retry_after_seconds=retry_after_seconds,
            retryable=retryable,
        )


class AskEvaluationForbidden(AskEvaluationError):
    status_code = 403
    reason = "forbidden_role"
    retryable = False
    default_message = "Only librarians can evaluate Ask answers."


class AskEvaluationExpired(AskEvaluationError):
    status_code = 404
    reason = "eval_expired"
    retryable = True
    default_message = "This evaluation token has expired. Ask the question again."


class AskEvaluationInProgress(AskEvaluationError):
    status_code = 409
    reason = "eval_in_progress"
    retryable = True
    default_message = "An evaluation is already running. Please wait and try again."

    def __init__(self, retry_after_seconds: int | None = 5):
        super().__init__(retry_after_seconds=retry_after_seconds)


class AskEvaluationUnavailable(AskEvaluationError):
    status_code = 503
    reason = "eval_unavailable"
    retryable = False
    default_message = "AI evaluation is temporarily unavailable."


class _TokenLimiter:
    """Shared in-process sliding 60-second token budget.

    Ask records the actual tokens of its answer call here; the judge reserves
    an estimate before each call and then settles it to the actual usage.
    """

    WINDOW_SECONDS = 60

    def __init__(self, budget: int, clock=None, sleeper=None):
        self.budget = int(budget)
        self._events: deque[list] = deque()
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic
        self._sleeper = sleeper or time.sleep

    def _prune(self, now: float) -> None:
        while self._events and self._events[0][0] <= now - self.WINDOW_SECONDS:
            self._events.popleft()

    def _used(self) -> int:
        return sum(int(event[1]) for event in self._events)

    def record(self, tokens: int | None) -> None:
        """Record already-spent tokens (never waits)."""
        if not tokens or tokens <= 0:
            return
        with self._lock:
            now = self._clock()
            self._prune(now)
            self._events.append([now, int(tokens)])

    def reserve(self, tokens: int, deadline: float | None = None):
        """Block until `tokens` fit in the window, then reserve the estimate.

        Returns the reservation event so the caller can settle it to the real
        usage after the provider call. Raises RepositoryQATimeout if waiting
        would pass the evaluation deadline.
        """
        estimate = max(0, int(tokens))
        while True:
            with self._lock:
                now = self._clock()
                self._prune(now)
                if (
                    self.budget <= 0
                    or not self._events
                    or self._used() + estimate <= self.budget
                ):
                    event = [now, estimate]
                    self._events.append(event)
                    return event
                wait = self.WINDOW_SECONDS - (now - self._events[0][0]) + 0.05
            wait = max(0.05, wait)
            if deadline is not None and self._clock() + wait > deadline:
                raise RepositoryQATimeout()
            # Sleep in short slices when a deadline exists so a timeout can
            # abort promptly; otherwise wait for the oldest event to expire.
            self._sleeper(min(wait, 1.0) if deadline is not None else wait)

    def settle(self, event, actual_tokens: int | None) -> None:
        if event is None:
            return
        with self._lock:
            event[1] = max(0, int(actual_tokens or 0))

    def clear(self) -> None:
        with self._lock:
            self._events.clear()


class _EvalStore:
    """Bounded in-memory eval entries; nothing is written to disk."""

    def __init__(self, ttl_seconds: int, max_entries: int, clock=None):
        self.ttl_seconds = int(ttl_seconds)
        self.max_entries = int(max_entries)
        self._clock = clock or time.monotonic
        self._data: OrderedDict[str, dict] = OrderedDict()
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        while self._data:
            token, entry = next(iter(self._data.items()))
            if entry["expires_at"] > now:
                break
            self._data.pop(token, None)

    def create(self, question: str, answer_prose: str, retrieval_context: list) -> str:
        token = secrets.token_urlsafe(24)
        now = self._clock()
        with self._lock:
            self._prune(now)
            while len(self._data) >= self.max_entries and self._data:
                self._data.popitem(last=False)
            self._data[token] = {
                "question": question,
                "answer_prose": answer_prose,
                "retrieval_context": list(retrieval_context),
                "expires_at": now + self.ttl_seconds,
                "result": None,
            }
        return token

    def get(self, token: str) -> dict | None:
        now = self._clock()
        with self._lock:
            self._prune(now)
            return self._data.get(token)

    def set_result(self, token: str, result: dict) -> None:
        with self._lock:
            entry = self._data.get(token)
            if entry is not None and entry["expires_at"] > self._clock():
                entry["result"] = result

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


def _load_deepeval():
    """Import DeepEval lazily. Any failure becomes eval_unavailable."""
    try:
        from deepeval.metrics import AnswerRelevancyMetric, FaithfulnessMetric
        from deepeval.models import DeepEvalBaseLLM
        from deepeval.test_case import LLMTestCase
    except Exception:
        logger.warning("Ask evaluation unavailable (reason=eval_unavailable)")
        raise AskEvaluationUnavailable() from None
    return {
        "DeepEvalBaseLLM": DeepEvalBaseLLM,
        "FaithfulnessMetric": FaithfulnessMetric,
        "AnswerRelevancyMetric": AnswerRelevancyMetric,
        "LLMTestCase": LLMTestCase,
    }


def _chat_groq_factory(**kwargs):
    from langchain_groq import ChatGroq

    return ChatGroq(**kwargs)


def _strip_citation_markers(text: str) -> str:
    cleaned = _CITATION_MARKER_RE.sub("", text or "")
    return " ".join(cleaned.split())


def _usage_total(response) -> int | None:
    usage = getattr(response, "usage_metadata", None)
    if isinstance(usage, dict) and usage.get("total_tokens"):
        try:
            return int(usage["total_tokens"])
        except (TypeError, ValueError):
            return None
    metadata = getattr(response, "response_metadata", None) or {}
    token_usage = metadata.get("token_usage") if isinstance(metadata, dict) else None
    if isinstance(token_usage, dict) and token_usage.get("total_tokens"):
        try:
            return int(token_usage["total_tokens"])
        except (TypeError, ValueError):
            return None
    return None


def _message_text(response) -> str:
    content = getattr(response, "content", response)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)
    return str(content or "")


def _build_judge_llm(DeepEvalBaseLLM, limiter: _TokenLimiter, deadline: float):
    """Create the Groq judge class lazily (so deepeval is never imported at
    module load time)."""

    class GroqJudgeLLM(DeepEvalBaseLLM):
        def __init__(self):
            super().__init__(model=LLM_MODEL)

        def load_model(self):
            # temperature 0; no client retries; JSON mode. Whether Groq
            # accepts response_format for this model is verified live only.
            return _chat_groq_factory(
                model=LLM_MODEL,
                api_key=GROQ_API_KEY,
                temperature=0,
                max_retries=0,
                model_kwargs={
                    "reasoning_effort": "low",
                    "include_reasoning": False,
                    "response_format": {"type": "json_object"},
                },
            )

        def get_model_name(self):
            return LLM_MODEL

        def _sleep_with_deadline(self, seconds: float) -> None:
            remaining = max(0.0, deadline - time.monotonic())
            if remaining <= 0:
                raise RepositoryQATimeout()
            time.sleep(min(seconds, remaining))

        def _invoke(self, prompt: str) -> str:
            if time.monotonic() > deadline:
                raise RepositoryQATimeout()

            estimated = max(1, len(prompt) // 4 + 400)
            reservation = limiter.reserve(estimated, deadline=deadline)

            def _call():
                return self.model.invoke(prompt)

            try:
                try:
                    response = _call()
                except Exception as exc:
                    if not _is_groq_error(exc):
                        logger.warning("Ask evaluation judge call failed (reason=ai_unavailable)")
                        raise RepositoryQAUnavailable() from None
                    mapped = _provider_exception(exc)
                    retry_after = mapped.retry_after_seconds
                    if mapped.reason == "ai_rate_limited" and retry_after is not None:
                        if retry_after > 60:
                            raise mapped from None
                        logger.info(
                            "Ask evaluation judge rate limited; retrying once "
                            "(retry_after=%s)", retry_after,
                        )
                        self._sleep_with_deadline(retry_after)
                        # The rejected call spent nothing; reserve again for
                        # the retry so every call waits on the shared budget.
                        limiter.settle(reservation, 0)
                        reservation = limiter.reserve(estimated, deadline=deadline)
                        try:
                            response = _call()
                        except Exception as retry_exc:
                            if not _is_groq_error(retry_exc):
                                raise RepositoryQAUnavailable() from None
                            raise _provider_exception(retry_exc) from None
                    else:
                        # Daily limits and other errors stop immediately.
                        if (
                            mapped.reason == "ai_rate_limited"
                            and mapped.retry_after_seconds is None
                        ):
                            mapped.retry_after_seconds = 60
                        raise mapped from None
                total = _usage_total(response)
                limiter.settle(reservation, total)
                if total:
                    logger.info(
                        "Ask evaluation judge call usage (total=%d)", total,
                    )
                return _message_text(response)
            except RepositoryQAError:
                # Keep the estimate as a conservative charge on failure.
                raise

        def generate(self, prompt, *args, **kwargs):
            # `schema` (when supplied by deepeval) is intentionally ignored:
            # the model runs in JSON mode and returns a JSON string.
            return self._invoke(prompt)

        async def a_generate(self, prompt, *args, **kwargs):
            return await asyncio.to_thread(self._invoke, prompt)

    return GroqJudgeLLM()


class _AskEvaluationService:
    def __init__(self):
        self.limiter = _TokenLimiter(ASK_EVAL_TPM_BUDGET)
        self.store = _EvalStore(ASK_EVAL_TTL_SECONDS, ASK_EVAL_MAX_ENTRIES)
        self._busy = threading.Lock()
        self._user_lock = threading.Lock()
        self._user_last: dict[int, float] = {}

    # ── token creation (called from Ask) ─────────────────────────────

    def create_token(self, question: str, answer_prose: str, retrieval_context: list) -> str:
        return self.store.create(question, answer_prose, retrieval_context)

    def record_answer_usage(self, response) -> None:
        try:
            self.limiter.record(_usage_total(response))
        except Exception:
            pass

    # ── evaluation ───────────────────────────────────────────────────

    def _check_user_rate(self, user_id: int) -> None:
        if ASK_EVAL_RATE_LIMIT_SECONDS <= 0:
            return
        now = time.monotonic()
        with self._user_lock:
            last = self._user_last.get(user_id)
            if last is not None and now - last < ASK_EVAL_RATE_LIMIT_SECONDS:
                wait = max(1, int(ASK_EVAL_RATE_LIMIT_SECONDS - (now - last)) + 1)
                raise RepositoryQARateLimited(
                    message="Please wait before starting another evaluation.",
                    retry_after_seconds=wait,
                )
            self._user_last[user_id] = now

    def _write_debug_reason(self, metric_name: str, reason) -> None:
        if not ASK_EVAL_DEBUG_REASONS or not ASK_EVAL_DEBUG_REASONS_FILE:
            return
        if not isinstance(reason, str) or not reason:
            return
        try:
            with open(ASK_EVAL_DEBUG_REASONS_FILE, "a", encoding="utf-8") as handle:
                handle.write(
                    f"{datetime.now(timezone.utc).isoformat()} {metric_name}: "
                    f"{reason}\n"
                )
        except Exception:
            logger.warning("Ask evaluation debug reason could not be written")

    def _run_with_lock(self, entry: dict, deadline: float) -> dict:
        if not self._busy.acquire(blocking=False):
            raise AskEvaluationInProgress()
        try:
            return self._run_evaluation(entry, deadline)
        finally:
            self._busy.release()

    def _run_evaluation(self, entry: dict, deadline: float) -> dict:
        if time.monotonic() > deadline:
            raise RepositoryQATimeout()

        loaded = _load_deepeval()
        judge = _build_judge_llm(loaded["DeepEvalBaseLLM"], self.limiter, deadline)
        test_case = loaded["LLMTestCase"](
            input=entry["question"],
            actual_output=_strip_citation_markers(entry["answer_prose"]),
            retrieval_context=list(entry["retrieval_context"]),
        )

        metric_classes = {
            "faithfulness": loaded["FaithfulnessMetric"],
            "answer_relevancy": loaded["AnswerRelevancyMetric"],
        }
        scores: dict[str, float] = {}
        failed: list[str] = []

        for name in _METRIC_NAMES:
            if time.monotonic() > deadline:
                raise RepositoryQATimeout()
            try:
                metric = metric_classes[name](
                    model=judge,
                    threshold=0.5,
                    async_mode=False,
                    strict_mode=False,
                    include_reason=ASK_EVAL_DEBUG_REASONS,
                )
                score = metric.measure(
                    test_case,
                    _show_indicator=False,
                    _log_metric_to_confident=False,
                )
                scores[name] = float(score)
                if ASK_EVAL_DEBUG_REASONS:
                    self._write_debug_reason(name, getattr(metric, "reason", None))
                logger.info("Ask evaluation metric complete (metric=%s)", name)
            except RepositoryQAError:
                # Provider/timeout/daily errors are not partial results.
                raise
            except Exception as exc:
                if _is_groq_error(exc):
                    raise _provider_exception(exc) from None
                failed.append(name)
                logger.warning(
                    "Ask evaluation metric failed (metric=%s reason=metric_failed)", name
                )

        if not scores:
            raise RepositoryQAUnavailable()

        status = EVAL_PARTIAL_STATUS if failed else EVAL_STATUS
        return {
            "status": status,
            "faithfulness": scores.get("faithfulness"),
            "answer_relevancy": scores.get("answer_relevancy"),
            "judge": JUDGE_LABEL,
            "model": LLM_MODEL,
            "evaluated_at": datetime.now(timezone.utc).isoformat(),
        }

    async def evaluate(self, eval_token: str, user_id: int, db) -> dict:
        if not ASK_EVAL_ENABLED:
            raise AskEvaluationUnavailable()

        entry = self.store.get(eval_token)
        if entry is None:
            raise AskEvaluationExpired()
        if entry.get("result") is not None:
            return dict(entry["result"])

        # A second request while an evaluation is running must be 409, not
        # the short double-click guard's 429.
        if self._busy.locked():
            raise AskEvaluationInProgress()
        self._check_user_rate(user_id)

        deadline = time.monotonic() + ASK_EVAL_TIMEOUT_SECONDS
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(self._run_with_lock, entry, deadline),
                timeout=ASK_EVAL_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning("Ask evaluation timed out (reason=ai_timeout)")
            raise RepositoryQATimeout() from None

        self.store.set_result(eval_token, result)

        # Scores only; a storage failure must never block the response.
        try:
            from models import AskEvaluation

            db.add(AskEvaluation(
                faithfulness=result.get("faithfulness"),
                answer_relevancy=result.get("answer_relevancy"),
                judge=result.get("judge", JUDGE_LABEL),
                model=result.get("model", LLM_MODEL),
            ))
            await db.commit()
        except Exception:
            try:
                await db.rollback()
            except Exception:
                pass
            logger.warning("Ask evaluation row could not be stored (reason=storage_failed)")

        return dict(result)


ask_evaluation_service = _AskEvaluationService()
