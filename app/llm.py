"""Optional LLM wrapper with token/latency/cost tracking. The platform runs deterministically without a key."""
import os, time
from . import db

class LLM:
    def __init__(self):
        self.model = os.getenv("ESG_LLM_MODEL", "claude-sonnet-5-5")
        self.client = None
        if os.getenv("ANTHROPIC_API_KEY"):
            try:
                import anthropic; self.client = anthropic.Anthropic()
            except Exception:
                self.client = None
    @property
    def available(self): return self.client is not None

    def complete(self, task_id, system, prompt, max_tokens=500):
        if not self.client: return None
        t0, err, txt, ti, to = time.time(), None, None, 0, 0
        try:
            r = self.client.messages.create(model=self.model, max_tokens=max_tokens, system=system,
                                            messages=[{"role": "user", "content": prompt}])
            txt = "".join(b.text for b in r.content if getattr(b, "type", "") == "text")
            ti, to = r.usage.input_tokens, r.usage.output_tokens
        except Exception as e:
            err = str(e)[:300]
        cost = ti / 1e6 * float(os.getenv("ESG_PRICE_IN_PER_MTOK", 3)) + to / 1e6 * float(os.getenv("ESG_PRICE_OUT_PER_MTOK", 15))
        db.x("INSERT INTO llm_calls(task_id,model,tokens_in,tokens_out,latency_ms,cost_usd,error,ts) VALUES(?,?,?,?,?,?,?,?)",
             (task_id, self.model, ti, to, int((time.time() - t0) * 1000), cost, err, db.now()))
        return txt
