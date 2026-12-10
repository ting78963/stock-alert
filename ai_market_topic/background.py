"""Opt-in research queue; never block the original notification path."""
import os
import logging
import queue
import threading
from .service import research_stock
from .memory_guard import has_headroom

log = logging.getLogger(__name__)

class ResearchWorker:
    def __init__(self, deliver, research=research_stock, capacity=8, memory_check=has_headroom):
        self.memory_check = memory_check
        self.deliver = deliver
        self.research = research
        self.queue = queue.Queue(maxsize=capacity)
        self.lock = threading.Lock()
        self.thread = None

    def submit(self, code, name, english="", domain=""):
        if os.getenv("AI_MARKET_TOPIC_ENABLED", "0") != "1":
            return False
        try:
            with self.lock:
                if self.thread is None or not self.thread.is_alive():
                    self.thread = threading.Thread(target=self._run, daemon=True, name="ai-market-topic")
                    self.thread.start()
                self.queue.put_nowait((code,name,english,domain))
            return True
        except Exception:
            log.warning("AI research enqueue skipped", exc_info=True)
            return False

    def _run(self):
        while True:
            args = self.queue.get()
            try:
                if not self.memory_check():
                    log.warning("AI research skipped: insufficient memory headroom")
                    continue
                result = self.research(*args)
                if not result.get("error") and result.get("flex") and any(result.get("clean", {}).values()):
                    self.deliver(result)
            except Exception:
                log.warning("AI research failed for %s", args[0], exc_info=True)
            finally:
                self.queue.task_done()
