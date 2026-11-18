import logging
import boto3
from botocore.config import Config

from .bedrock_client import error_label

logger = logging.getLogger("shadow")

# botocore defaults (60s timeouts, 5 attempts) let an unreachable endpoint stall the run for minutes.
_S3_CONFIG = Config(connect_timeout=5, read_timeout=10, retries={"max_attempts": 2})


class KnowledgeBase:
    def __init__(self, cfg):
        self._bucket = cfg.kb_s3_bucket
        self._key = cfg.kb_s3_key
        self._max_chars = cfg.max_context_chars
        self._content = ""

    def load(self):
        if self._bucket and self._key:
            try:
                resp = boto3.client("s3", config=_S3_CONFIG).get_object(Bucket=self._bucket, Key=self._key)
                self._content = resp["Body"].read().decode("utf-8")
                logger.info(f"KB loaded from S3: {len(self._content)} chars")
                return
            except Exception as e:
                logger.warning("S3 KB failed: %s", error_label(e))
        logger.warning("No KB available")

    def build_context(self, issue_text):
        context = self._content
        if len(context) > self._max_chars:
            context = self._truncate_by_relevance(context, issue_text)
        return context

    def _truncate_by_relevance(self, content, issue_text):
        keywords = set(issue_text.lower().split())
        sections = content.split("\n## ")
        if len(sections) <= 1:
            return content[:self._max_chars]
        lowered = [s.lower() for s in sections]
        scored = sorted(((sum(1 for w in keywords if w in lowered[i]) + max(0, 10 - i), i, s)
                         for i, s in enumerate(sections)), reverse=True)
        picked, total = [], 0
        for _, i, s in scored:
            chunk = f"\n## {s}" if i else s  # only the preamble has no heading
            if total + len(chunk) <= self._max_chars:  # a smaller later section may still fit
                picked.append((i, chunk))
                total += len(chunk)
        result = "".join(chunk for _, chunk in sorted(picked)).lstrip("\n")
        # No section fit; head-truncate rather than run the model blind.
        if not result:
            return content[:self._max_chars]
        return result
