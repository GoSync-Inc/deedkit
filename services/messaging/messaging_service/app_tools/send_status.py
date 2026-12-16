"""Direct and composite receipt selectors. Neither read advances an intent."""
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from pydantic import Field, StrictStr

from ..tool_types import no_schema_default


def register_send_status(mcp, call, read):
    @mcp.tool(structured_output=True,annotations=read)
    def get_send_status(ctx: Context,
                        send_id: Annotated[StrictStr | None,Field(json_schema_extra=no_schema_default)]=None,
                        request_id: Annotated[StrictStr | None,Field(
                            description="Original key of a direct send only. A composite parent key cannot recover its result here.",
                            json_schema_extra=no_schema_default)]=None,
                        parent_request_id: Annotated[StrictStr | None,Field(
                            description="Original request_id of messages_send only.",
                            json_schema_extra=no_schema_default)]=None,
                        confirm_token: Annotated[StrictStr | None,Field(
                            description="Original messages_send preview token. Reading never consumes a preview.",
                            json_schema_extra=no_schema_default)]=None
                        ) -> dict[str,Any]:
        """Read your own scoped send result and separate delivery_receipt observations.
        Pass exactly one selector. For direct sends use send_id or the original request_id.
        For messages_send use confirm_token if supplied, otherwise parent_request_id.
        replacement_used means another preview was used. Do not assume the old recipient.
        A parent record alone proves neither queueing nor delivery. Check each observed step.
        Never use a composite parent key as request_id. It can match an unrelated direct send.
        Provider acceptance is not recipient delivery/read. Missing receipts are unknown;
        exact provider times remain null. A sent result adds messenger_reports (the receipt
        levels this chat can ever report) and receipt_state (pending, overdue, delivered, read,
        played, not_reported, receipt_error or unknown). Never sends, retries or marks a chat read.
        """
        values = dict(send_id=send_id, request_id=request_id, parent_request_id=parent_request_id,
                      confirm_token=confirm_token)
        return call(ctx, 'get_send_status', **{k: v for k, v in values.items() if v is not None})
