    def send(self, chat_id: str, text: str) -> SendResult:
        \"\"\"Send *text* to Slack conversation *chat_id*.

        Slack allows up to 40,000 characters per message, so no splitting
        is needed for normal assistant responses.
        \"\"\"
        if self._client is None:
            return SendResult(ok=False, error="Slack client not initialized")
        try:
            resp = self._client.chat_postMessage(channel=chat_id, text=text, mrkdwn=True)
            message_id: str | None = resp.get("ts") or None
            return SendResult(ok=True, message_id=message_id)
        except Exception as exc:
            log.error("Slack: send failed to %s: %s", chat_id, exc)
            return SendResult(ok=False, error=str(exc))