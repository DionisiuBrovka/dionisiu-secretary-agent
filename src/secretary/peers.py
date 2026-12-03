class Peers:
    def __init__(self, peers, timeout):
        self.peers, self.timeout = peers, timeout

    async def peer_ask(
        self, peer_id: str, text: str, context_id: str = "", task_id: str = ""
    ):
        """Send specific text to a configured A2A peer after owner confirmation."""
        import httpx
        from a2a.client import ClientConfig, create_client
        from a2a.helpers import new_text_message
        from a2a.types import AgentCard, AgentInterface, Role, SendMessageRequest
        from google.protobuf.json_format import MessageToDict

        if not text.strip() or len(text.encode()) > 16000:
            raise ValueError(
                "Текст сообщения должен быть непустым и не превышать 16 КиБ."
            )
        peer = self.peers[peer_id]
        card = AgentCard(
            name=peer_id,
            version="1",
            description="Configured A2A peer",
            supported_interfaces=[
                AgentInterface(
                    url=peer.url, protocol_binding="JSONRPC", protocol_version="1.0"
                )
            ],
        )
        token = peer.bearer_token.get_secret_value()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with httpx.AsyncClient(
            headers=headers,
            timeout=self.timeout,
            follow_redirects=False,
            trust_env=False,
        ) as http:
            client = await create_client(
                card, client_config=ClientConfig(httpx_client=http, streaming=False)
            )
            try:
                message = new_text_message(text, role=Role.ROLE_USER)
                if context_id:
                    message.context_id = context_id
                if task_id:
                    message.task_id = task_id
                async for response in client.send_message(
                    SendMessageRequest(message=message)
                ):
                    payload = MessageToDict(response)
                    task = payload.get("task")
                    if task:
                        # Keep files out of the model context.
                        payload = {
                            "task": {k: v for k, v in task.items() if k != "history"}
                        }
                        for artifact in payload["task"].get("artifacts", []):
                            artifact["parts"] = [
                                part
                                for part in artifact.get("parts", [])
                                if "raw" not in part
                            ]
                    return payload
                raise RuntimeError("Удалённый A2A-агент не вернул ответ.")
            finally:
                await client.close()
