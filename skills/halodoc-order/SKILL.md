---
name: halodoc-order
description: Carry one owner Halodoc order through Android doctor consultation, physician prescription, pharmacy delivery and associated WhatsApp replies in Grok's existing conversation context.
---

Keep one order document in the caller's existing conversation. Retain the owner's
actual goal/words, supplied facts and source turns, unknown questions, consultation,
physician-issued prescription and order references, participant bindings, subscription
cursors, request/send IDs, outstanding questions and cancellation. Pass only the
relevant slice to the phone; merge its result into this same document. The document
is caller context, not a new server object or an authority token.

Start one `android_agent` task on the authorized device/session with a durable
request_id and the owner's verbatim instruction. For subscribed-chat orders set
relay_messages=true. Use get on that task or fetch its authenticated wake.
Relay a question with reply on the original request, device, session, native thread,
turn and item. For async questions use a stable message_id and the exact owner's
answer. For RPC questions preserve the native_request_id and answer every question ID.
An accepted input receipt records the answer entering the conversation. Obtain the
physician and order references from subsequent observed data. Keep the existing
basket/payment confirmation and handoff rules. A new start is a new task.

Explain the owner's supplied clinical facts to the actual physician. If a doctor
asks an unknown question, return that exact question to the owner and retain it as
unknown until answered. Do not turn unknown into “no”, invent an indication, diagnosis
or symptoms, or create a prescription. Preserve the physician's reference unchanged;
the physician may decline requested medicine. The route may start at consultation
or redirect from checkout: follow observed app state.

For WhatsApp, bind account/chat/sender to this order from the owner's explicit
identification or authenticated order details. A sender claiming an order number,
a contact name or a subscription label is insufficient. A shared pharmacy chat may
contain several orders: ambiguous messages need clarification before joining them.
Use `messages_get_context(message_id=...)` to read the actual incoming message.
Keep medical facts with the doctor; give logistics participants only needed delivery
facts. Under the recorded order goal and AGENTS.md's Halodoc exception, use
`messages_send_message(account=..., chat_id=..., reply_to=<archive incoming message>,
text=..., request_id=...)` for bound replies. Each reply has a distinct ID retained
before sending. This skill grants no credentials or provider access.

For a logistics gap such as which entrance serves the confirmed reception, ask the
bound delivery participant to clarify before interrupting the owner. Keep the known
handoff explicit; do not invent an entrance. Unknown clinical facts still go to the owner.

Use `messages_get_send_status(send_id=...)` or the original request_id after a lost
enqueue response. `queued` is pending, `sent` is provider acceptance, and delivery
needs separate receipt evidence. On `unknown`, inspect context/status without
resending, even with the same text and a fresh ID; keep the unresolved send and tell
the owner. Cancellation stops new sends; it cannot recall an already dispatched
WhatsApp message. Report any pending/uncertain send when cancelling.

For later incoming messages, reuse an existing authorized subscription or create
`messages_create_subscription(chat_ids=[...], sender_ids=[...], label=<opaque goal
id>, kinds=["message.created"], direction="incoming")`. Inspect
`messages_get_subscription_events(subscription_id=..., after=..., detail="compact")`
without ACK. Store the subscription ID/cursor-to-goal mapping in the caller context.
Labels/hints carry no clinical text. A configured wake can resume the same caller;
creation alone does not configure or prove a Grok wake. No new endpoint, session,
grant, ACK or phone skill installation is part of this recipe.

On owner cancellation, unknown medical facts or a question beyond the order, return
the unresolved item and evidence to the owner. Calls, provider sessions, auth/access
changes and the five reserved owner decisions retain their existing rules.

Repository evidence is in docs/operations/halodoc-order-workflow.md; it is unnecessary
at runtime. This is an outer Grok/caller skill; do not copy patient context into
reusable phone navigation skills.
