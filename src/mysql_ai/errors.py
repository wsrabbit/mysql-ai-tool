class ToolError(Exception):
    """Only these deliberately sanitized messages may reach clients."""

    def __init__(self, code: str, message: str, *, node: str | None = None, position=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.node = node
        self.position = position

    def payload(self) -> dict:
        error = {"code": self.code, "message": self.message}
        if self.node is not None:
            error.update(node=self.node, position=self.position)
        return {"ok": False, "error": error}
