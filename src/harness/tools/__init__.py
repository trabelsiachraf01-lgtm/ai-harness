import platform
from pathlib import Path

from harness.config import LLMConfig, workspace_root
from harness.permissions import Permissions
from harness.tools.base import Tool, ToolError
from harness.tools.edit import Edit
from harness.tools.ocr import MistralOcr
from harness.tools.fetch_url import FetchUrl
from harness.tools.plan import Plan
from harness.tools.read import Read
from harness.tools.read_document import ReadDocument
from harness.tools.registry import ToolRegistry, ToolResult
from harness.tools.web_search import USAGE as SEARCH_USAGE, web_search_spec
from harness.tools.write import Write


def default_registry(root: Path | None = None, permissions: Permissions | None = None,
                     config: LLMConfig | None = None) -> ToolRegistry:
    """Without `permissions`, everything that needs approval is denied. Without a `config` with an API
    key, read_document cannot OCR."""
    cwd = root or workspace_root()
    ocr = MistralOcr(config) if config and config.api_key else None
    tools = [Plan(), Read(cwd), ReadDocument(cwd, ocr), Write(cwd), Edit(cwd), FetchUrl()]
    environment = f"{'macOS' if platform.system() == 'Darwin' else platform.system()}, workspace: {cwd}"
    return ToolRegistry(tools=tools, server_tools=[web_search_spec()], permissions=permissions or Permissions(),
                        server_notes=[SEARCH_USAGE], environment=environment)


__all__ = ["Tool", "ToolError", "ToolRegistry", "ToolResult", "default_registry"]
