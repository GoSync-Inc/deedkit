/** messages_send files: an upload, an archived file or a small file inline (at most 262144 decoded bytes per call). */
export type MessagesSendFile = ({upload_id:string} | {attachment_id:string} | {name:string; mime:string; base64:string}) & {mode?:string};
export interface MessagesSendArguments {
  to?: string; account?: string; reply_to?: string; text?: string; files?: MessagesSendFile[];
  format?: 'plain'|'markdown'|'html'; dry_run?: boolean; confirm_token?: string; request_id?: string;
  resume?: boolean; wait_s?: number;
}
export type ReplyReason = 'no_reply_needed' | 'spam_or_mailing' | 'handled_elsewhere' | 'other';
export type Json = null | boolean | number | string | Json[] | {[key: string]: Json};
export type Arguments = {[key: string]: Json};
/** Archive search; live (Telegram, first page only) also asks Telegram itself (ANYM-478). */
export type SearchArgs = Arguments & {
  /** off (default): archive only; auto: only when the archive answer is thin; on: always. */
  live?: 'off' | 'auto' | 'on';
  /** One wait for all live searches, 0-20 seconds (default 15). */
  wait_s?: number | null;
  /** Keep one per intent: a repeat queues no new provider request. */
  request_id?: string;
};
/** Reply-queue promotional filter (ANYM-427); exclude is the default for awaiting_reply=true. */
export type PromotionalFilter = 'exclude' | 'include' | 'only';
export type ListChatsArgs = Arguments & {awaiting_reply?: boolean; exclude_likely_broadcasts?: boolean;
  include_muted?: boolean; promotional?: PromotionalFilter};
export type ListChatsResult = Record<string, unknown> & {
  items: Array<Record<string, unknown> & {
    /** Compact conversation hint; likely_promotional and promotional_basis are absent when not promotional. */
    awaiting_reply?: boolean | (Record<string, unknown> & {likely_promotional?: true;
      promotional_basis?: 'business_sender' | 'repeated_days'});
    awaiting_reply_likely_promotional?: true;
    awaiting_reply_promotional_basis?: 'business_sender' | 'repeated_days'}>;
  next_cursor?: string | null;
  awaiting_reply_total?: number;
  /** Present only with promotional=exclude and awaiting_reply=true; absent means none. */
  excluded_promotional_total?: number;
  excluded_likely_broadcasts_total?: number;
  muted_total?: number};
export type MessageFormat = 'plain' | 'markdown' | 'html';
export interface MessageContent {
  account: string;
  text: string;
  reply_to?: string;
  format?: MessageFormat;
  link_preview?: boolean;
  allow_lossy?: boolean;
  /** ANYM-986, archive-chat sends: `{within: '6h'}` (`<n>m`, `<n>h` or `<n>d`, 60 seconds to 14 days). Once the message is sent the
   * server creates a `reply_to_send` subscription with a silence timer on the chosen or sole enabled endpoint of your key. The preview shows
   * it and its digest binds it: send the same value. */
  await_reply?: {within: string; endpoint_id?: string};
}
/** Exactly one recipient: an archive chat_id, a phone number on a native WhatsApp account (ANYM-532), or a
 * Telegram username or shared contact message ID (ANYM-643, ANYM-1004). */
export type MessageRecipient = {chat_id: string; phone?: never; username?: never; contact_message_id?: never} | {phone: string; chat_id?: never; username?: never; contact_message_id?: never} | {username: string; chat_id?: never; phone?: never; contact_message_id?: never} | {contact_message_id: string; chat_id?: never; phone?: never; username?: never};
export type MessageDraft = MessageContent & MessageRecipient;
export type MessageAction = MessageDraft & MessageActionFields;
export interface MessageActionFields {
  request_id: string;
  preview_digest?: string;
  /** Bounded receipt wait, 0–25 seconds. Zero is omitted for older servers. */
  wait_s?: number;
  /** ANYM-736, chat_id sends only: the archive ID of the newest message you read in this chat. Newer eligible
   * messages refuse the send as `chat_changed_since_seen` and nothing is queued. */
  expected_last_message_id?: string;
  /** With `expected_last_message_id`: `any_message` (default) or `outgoing_only` (only the owner's own messages count). */
  guard?: 'any_message' | 'outgoing_only';
  /** ANYM-748, chat_id sends: `true` sends even while your earlier send of the same content to this chat is still
   * queued, dispatching or unknown (refused `duplicate_send_unresolved` otherwise). */
  allow_duplicate?: boolean;
}
export interface MessengerOperationPreview {
  account: string;
  operation: string;
  chat_id?: string;
  message_id?: string;
  /** Exact archived message revision; required by the selected message action. */
  expected_revision?: number;
  /** Strict allowlisted parameters from listMessengerOperations, never a raw RPC payload. */
  parameters?: Arguments;
  /** Accepted so preview and execute share arguments; ignored and never reserved. */
  request_id?: string;
}
export interface MessengerOperationAction extends MessengerOperationPreview {
  request_id: string;
  /** Required for mutations; binds payload but never proves owner approval. */
  preview_digest?: string;
  /** Bounded receipt wait, 0–25 seconds. Zero is omitted for older servers. */
  wait_s?: number;
}
export interface FileUploadPreparation {
  account: string;
  chat_id: string;
  /** Basename only, no URL or server path. */
  filename: string;
  /** MIME type without parameters, e.g. image/jpeg. */
  mime: string;
  /** 1–33554432 bytes. */
  bytes: number;
  /** Lowercase SHA-256 of the exact original bytes. */
  sha256: string;
  /** Stable across explicit reconciliation/resume; never generate another ID after uncertainty. */
  request_id: string;
}
export interface FileUploadChunk {
  upload_id: string;
  offset: number;
  /** Canonical padded base64 for 1–262144 raw bytes. */
  data_base64: string;
}
export interface FileUploadStatus {
  upload_id: string;
  account: string;
  chat_id: string;
  filename: string;
  mime: string;
  bytes: number;
  sha256: string;
  offset: number;
  status: 'uploading' | 'ready' | 'expired';
  chunk_bytes: number;
  expires_at: string;
  changes_provider_state: false;
  owner_approval_verified_by_server: false;
}
export interface LocalFileUploadOptions {
  account: string;
  chat_id: string;
  request_id: string;
  /** Defaults to the local basename. */
  filename?: string;
  /** Defaults to application/octet-stream; use image/jpeg or image/png for photos. */
  mime?: string;
  signal?: AbortSignal;
}
export type SubscriptionEventKind = 'message.created' | 'message.edited' | 'message.deleted' |
  'message.status' | 'attachment.ready' | 'file.text.ready' | 'file.transcript.ready' |
  'file.description.ready' | 'file.processing.failed' | 'send.failed' | 'source.health' |
  'attachment.failed' | 'poll.updated' | 'contact.birthday';
export type SubscriptionOrigin = 'live' | 'live_recovered' | 'backfill' | 'reconcile' | 'fixture';
export type SubscriptionWakeRule = 'incoming_message' | 'owner_mention' | 'reply_to_owner' | 'reply_to_confirmed_send' |
  'reply_to_own_send';
export type SubscriptionChatType = 'private' | 'group' | 'channel' | 'unknown';
export interface SubscriptionSources {
  all_visible_chats: true;
  /** 1–64 account IDs inside the key's scope. */
  account_ids?: string[];
  include_channels?: boolean;
  include_bots?: boolean;
  /** 1–4 distinct types kept before any match (source_filters_disabled until the operator's switch).
   * WhatsApp chats are untyped (unknown) today; include_channels needs channel listed. */
  chat_types?: SubscriptionChatType[];
  /** ANYM-830: up to 40 chats the key can see, left out before any match (source_exclusions_disabled until the
   * operator's switch); replace with updateSubscription action set_exclusions. A preference, not authorization. */
  exclude_chats?: {account: string; chat: string}[];
}
export interface SubscriptionSelection {
  /** Frozen 1–64 authorized archive chat IDs, never names or arbitrary provider references. */
  chat_ids: string[];
  /** Exact verified account-scoped IDs in those chats, resolved through searchPeople. */
  sender_ids?: string[] | null;
  /** Defaults to message.created; file readiness is independent of message arrival. */
  kinds?: SubscriptionEventKind[] | null;
  direction?: '' | 'incoming' | 'outgoing' | 'both';
  /** Defaults to live; historical origins require explicit selection. */
  origins?: SubscriptionOrigin[] | null;
  /** Correlation only, not authority to schedule another task. */
  label?: string;
  /** Future zoned ISO timestamp, at most 366 days away. */
  expires_at?: string | null;
  /** Native immutable evidence only; alternatives are ORed. */
  text_any?: string[] | null;
  text_predicate?: {words?: string[]; substrings?: string[]; regex?: string;
    exclude_prefixes?: string[]; exclude_own_sends?: boolean} | null;
  wake_rules?: SubscriptionWakeRule[] | null;
  /** This credential's confirmed sent reference; required by reply_to_confirmed_send. */
  reply_to_send?: string | null;
  /** Your own endpoint from registerDeliveryEndpoint; needs delivery-write. */
  delivery?: {endpoint_id: string; delivery_policy?: Record<string,unknown>} | null;
  /** Events of a module the owner linked for your key, as capabilities subscriptions.module_events lists them; module_not_linked without a link. */
  module_sources?: {scope: string; types: string[]}[] | null;
}
/** Every chat the key can see now instead of chat_ids (dynamic_sources_disabled until the operator's switch). */
export interface DynamicSubscriptionSelection extends Omit<SubscriptionSelection,'chat_ids'|'sender_ids'|'reply_to_send'> {
  sources: SubscriptionSources;
}
export interface SubscriptionLifecycleAction {
  subscription_id: string;
  version: number;
  action: 'pause' | 'resume' | 'close' | 'set_exclusions';
  resume_policy?: 'catch_up' | 'skip';
  /** set_exclusions only: the whole new list (empty clears it); version and queued hints stay. */
  exclude_chats?: {account: string; chat: string}[];
  /** set_exclusions only: the definition's current sources.exclusions_revision (0 before its first list). */
  exclusions_revision?: number;
}
/** ANYM-827: where the server stands, on get_subscription, fetch and event pages; the server never sees your local cursor. */
export interface SubscriptionPositions {
  acked_through: number;
  /** Highest through_position of a retained receipt; never below acked_through. */
  fetched_through: number;
  open_receipts: number;
  oldest_open_receipt_expires_at: string|null;
  /** Retained (up to one hour) expired receipts that never got an ACK. */
  expired_unacked: number;
}
export interface SubscriptionPage {
  subscription_id: string;
  /** 1–100 references; default 50. Fetching never acknowledges them. */
  limit?: number;
  /** full (default) or compact: the same items, cursors and receipt without repeated blocks (recommended for pollers). */
  detail?: 'full'|'compact';
  /** Blocks a compact page adds back; ignored with detail full. */
  include?: Array<'subscription'|'delivery'|'metadata'|'reply_evidence'>;
}
export interface SubscriptionPageAck {
  subscription_id: string;
  /** Exact short-lived receipt issued by fetchSubscriptionEvents. */
  receipt: string;
  /** ack_version from the fetched page, not the subscription lifecycle version. */
  version: number;
}
export interface SubscriptionWait extends SubscriptionPage {
  /** 0–25 seconds; default 25. Explicit client deadlines still apply. */
  timeout?: number;
}
export interface SubscriptionDelivery {
  subscription_id: string;
  version: number;
  /** Opaque operator-registered UUID. Null or omission disables; never a URL. */
  receiver_id?: string | null;
  /** Your own endpoint UUID instead of receiver_id (never both); needs delivery-write. */
  endpoint_id?: string | null;
}
export interface DeliveryEndpointRegistration {
  /** 8–128 characters; repeat it with the same arguments to recover a lost response. */
  request_id: string;
  /** https on port 443 at a public host the operator's policy allows. */
  url: string;
  /** Your own whsec_<base64> secret (24–64 bytes); write-only, never returned. */
  signing_secret: string;
  label?: string;
  /** At most 4 headers sent with every delivery; values are write-only. */
  headers?: Record<string,string> | null;
}
export interface DeliveryEndpointUpdate {
  endpoint_id: string;
  version: number;
  action: 'rotate_secret' | 'set_headers' | 'pause' | 'resume';
  /** rotate_secret only; both signatures are sent for 24 hours. */
  new_secret?: string | null;
  /** set_headers only; {} clears them. */
  headers?: Record<string,string> | null;
}
export interface FeedbackReferences {
  /** At most 32 authorized archive IDs per reference type. */
  message_ids?: string[];
  chat_ids?: string[];
  subscription_ids?: string[];
}
export interface PrivateFeedback {
  request_id: string;
  category: 'bug' | 'feature' | 'quality' | 'other';
  /** 1–4000 characters; do not include credentials or private originals. */
  description: string;
  operation?: string | null;
  refs?: FeedbackReferences | null;
}
export declare const tools: readonly string[];
export declare class AnyMsgError extends Error {
  readonly code: string;
  readonly status: number;
  readonly requestId: string | null;
  readonly retryable: boolean;
}
export type CapabilitySection = 'identity' | 'accounts' | 'coverage' | 'tool_manifest' | 'search_options'
  | 'sending' | 'file_uploads' | 'subscriptions' | 'feedback' | 'messenger_operations' | 'limits';
export interface CapabilitiesArgs {
  detail?: 'summary' | 'full';
  sections?: CapabilitySection[];
}
export interface ListNegotiationsArgs {
  states?: Array<'open' | 'upcoming' | 'past' | 'cancelled' | 'stale'>;
  chat_types?: Array<'private' | 'group' | 'channel' | 'unknown'>;
  chat_ids?: string[];
  accounts?: string[];
  /** A person UUID or any resolve_target input. */
  person?: string;
  from_time?: string;
  to_time?: string;
  updated_since?: string;
  /** At most 50. */
  negotiation_ids?: string[];
  min_confidence?: 'low' | 'medium' | 'high';
  order?: 'awaiting_owner_first' | 'updated' | 'soonest';
  detail?: 'compact' | 'full';
  /** 1-50, default 20. */
  limit?: number;
  cursor?: string;
}
export declare class AnyMsgClient {
  constructor(options: {baseUrl: string; token: string; timeoutMs?: number;
    maxResponseBytes?: number; fetch?: typeof globalThis.fetch});
  call<T = Record<string, unknown>>(method: string, arguments_?: Arguments, options?: {signal?: AbortSignal}): Promise<T>;
  /** The short summary by default; detail 'full' is the whole payload, sections only those blocks. */
  capabilities(args?: CapabilitiesArgs): Promise<Record<string, unknown>>;
  prepareFileUpload(args: FileUploadPreparation, options?: {signal?: AbortSignal}): Promise<FileUploadStatus>;
  uploadFileChunk(args: FileUploadChunk, options?: {signal?: AbortSignal}): Promise<FileUploadStatus>;
  getFileUpload(args: {upload_id:string}, options?: {signal?: AbortSignal}): Promise<FileUploadStatus>;
  /** Stream a local regular file, reject changes, and stage only. Never previews or sends. */
  uploadFile(file: string, options: LocalFileUploadOptions): Promise<FileUploadStatus>;
  dismissReply(args: {chat_id: string; message_id: string; expected_revision: number; reason?: ReplyReason; note?: string}): Promise<Record<string, unknown>>;
  snoozeReply(args: {chat_id: string; message_id: string; expected_revision: number; until: string; note?: string}): Promise<Record<string, unknown>>;
  /** Undo this credential's dismissal or snooze of the exact hint; after an uncertain result read listReplyDismissals instead of retrying. */
  restoreReply(args: {chat_id: string; message_id: string; expected_revision: number}): Promise<Record<string, unknown>>;
  muteReplySource(args: {chat_id?: string; account?: string; sender_id?: string; reason?: ReplyReason; note?: string}): Promise<Record<string, unknown>>;
  unmuteReplySource(args: {chat_id?: string; account?: string; sender_id?: string}): Promise<Record<string, unknown>>;
  listReplyDismissals(args: {kind?: 'dismissed' | 'snoozed' | 'muted'; after?: string; limit?: number}): Promise<Record<string, unknown>>;
  /** Read only: everything being arranged now, one item per chat's negotiation, with next read calls (ANYM-909). */
  listNegotiations(args?: ListNegotiationsArgs): Promise<Record<string, unknown>>;
  listChats(args?: ListChatsArgs): Promise<ListChatsResult>;
  search(args?: SearchArgs): Promise<Record<string, unknown>>;
  searchPeople(args?: Arguments): Promise<Record<string, unknown>>;
  searchFiles(args?: Arguments): Promise<Record<string, unknown>>;
  getMessages(args: Arguments): Promise<Record<string, unknown>>;
  getContext(args: Arguments): Promise<Record<string, unknown>>;
  getSyncStatus(args?: Arguments): Promise<Record<string, unknown>>;
  resolveReference(args: Arguments): Promise<Record<string, unknown>>;
  getAttachment(args: Arguments): Promise<Record<string, unknown>>;
  /** Schedule bounded retrieval of an existing original; requires download. Poll getAttachment passively. */
  requestFileDownload(args: {attachment_id: string}): Promise<Record<string, unknown>>;
  getFileText(args: Arguments): Promise<Record<string, unknown>>;
  getFileSegments(args: Arguments): Promise<Record<string, unknown>>;
  getFileOccurrences(args: Arguments): Promise<Record<string, unknown>>;
  /** view: 'by_chat' returns a read-only per chat overview of new incoming messages (no receipt). */
  getUpdates(args?: Arguments): Promise<Record<string, unknown>>;
  ackUpdates(args: Arguments): Promise<Record<string, unknown>>;
  getReviews(args: Arguments): Promise<Record<string, unknown>>;
  recordReview(args: Arguments): Promise<Record<string, unknown>>;
  /** Passive rendering. Its digest binds the payload but does not prove owner approval. */
  previewMessage(args: MessageDraft): Promise<Record<string,unknown>>;
  /** Rich content requires the reviewed preview digest and exact owner confirmation. */
  sendMessage(args: MessageAction): Promise<Record<string,unknown>>;
  messagesSend(args: MessagesSendArguments): Promise<Record<string,unknown>>;
  getSendStatus(args: {send_id:string}): Promise<Record<string,unknown>>;
  /** ANYM-736: the `request_id` you chose for the send, which recovers a lost response (exactly one of the two keys). */
  getSendStatus(args: {request_id:string}): Promise<Record<string,unknown>>;
  /** Passive catalog and scoped permission read, with no provider request. */
  listMessengerOperations(args: {account:string}): Promise<Record<string,unknown>>;
  /** Passive validation; show exact targets, effects and warnings before owner confirmation. */
  previewMessengerOperation(args: MessengerOperationPreview): Promise<Record<string,unknown>>;
  /** Separate live-operation permissions and account opt-in; never retries submitted/unknown effects. */
  executeMessengerOperation(args: MessengerOperationAction): Promise<Record<string,unknown>>;
  /** Read a scoped receipt without another provider request. */
  getMessengerOperation(args: {operation_id:string}): Promise<Record<string,unknown>>;
  /** Requires explicit subscription-write; uncertain creations are never automatically retried. */
  createSubscription(args: SubscriptionSelection): Promise<Record<string,unknown>>;
  /** Dynamic sources instead of chat_ids (ANYM-522, chat_types ANYM-825). */
  createSubscription(args: DynamicSubscriptionSelection): Promise<Record<string,unknown>>;
  /** Current credential only; sources are masked after a permission/scope change. */
  listSubscriptions(args?: {limit?:number}): Promise<Record<string,unknown>>;
  /** Matcher catch-up is separate from live provider freshness and complete history. */
  getSubscription(args: {subscription_id:string}): Promise<Record<string,unknown>>;
  /** Version-checked local lifecycle operation; no messenger action or agent wake-up. */
  updateSubscription(args: SubscriptionLifecycleAction): Promise<Record<string,unknown>>;
  /** Passive matched-reference inspection, independent of the durable ACK position. */
  getSubscriptionEvents(args: SubscriptionPage & {after?:number}): Promise<Record<string,unknown>>;
  /** Fetch an unacknowledged page; receipt issuance requires explicit subscription-ack. */
  fetchSubscriptionEvents(args: SubscriptionPage, options?: {signal?:AbortSignal}): Promise<Record<string,unknown>>;
  /** ACK one issued page; no provider read-state change or automatic retry. */
  ackSubscriptionEvents(args: SubscriptionPageAck, options?: {signal?:AbortSignal}): Promise<Record<string,unknown>>;
  /** Bounded wait with reauthorization, no implicit ACK or provider polling. */
  waitForSubscriptionEvents(args: SubscriptionWait, options?: {signal?:AbortSignal}): Promise<Record<string,unknown>>;
  /** Select a registered receiver only. Receiver success never proves a host turn. */
  configureSubscriptionDelivery(args: SubscriptionDelivery, options?: {signal?:AbortSignal}): Promise<Record<string,unknown>>;
  /** Queue a synthetic hint without creating an archive event or acknowledging it. */
  testSubscription(args: {subscription_id:string; request_id:string}, options?: {signal?:AbortSignal}): Promise<Record<string,unknown>>;
  /** Register your own endpoint inside the operator's host policy; returns a signed test's result. */
  registerDeliveryEndpoint(args: DeliveryEndpointRegistration, options?: {signal?:AbortSignal}): Promise<Record<string,unknown>>;
  /** This credential's endpoints with header names and fingerprints, never secrets or header values. */
  listDeliveryEndpoints(args?: Record<string,never>, options?: {signal?:AbortSignal}): Promise<Record<string,unknown>>;
  /** Version-checked secret rotation, header change, pause or resume of your own endpoint. */
  updateDeliveryEndpoint(args: DeliveryEndpointUpdate, options?: {signal?:AbortSignal}): Promise<Record<string,unknown>>;
  /** Delete your own endpoint; bound subscriptions become pull-only. */
  deleteDeliveryEndpoint(args: {endpoint_id:string; version:number}, options?: {signal?:AbortSignal}): Promise<Record<string,unknown>>;
  /** One signed test delivery; the same request_id reads the same test back. */
  testDeliveryEndpoint(args: {endpoint_id:string; request_id:string}, options?: {signal?:AbortSignal}): Promise<Record<string,unknown>>;
  /** Your endpoint's delivery attempts, newest first, kept 7 days; never a body, header value or URL. */
  listDeliveryAttempts(args: {endpoint_id:string; limit?:number; before?:string}, options?: {signal?:AbortSignal}): Promise<Record<string,unknown>>;
  /** Store local private feedback; never forwards or publishes the description. */
  submitFeedback(args: PrivateFeedback, options?: {signal?:AbortSignal}): Promise<Record<string,unknown>>;
  /** Only the current credential's records, without former source references. */
  listFeedback(args?: {limit?:number}, options?: {signal?:AbortSignal}): Promise<Record<string,unknown>>;
  /** A maintainer key (feedback-maintainer-read): every agent's feedback metadata and the loop's released summary, oldest change first; never the description, references or notes. Pass the previous reply's next_cursor. */
  exportFeedbackMetadata(args?: {cursor?:string; limit?:number}, options?: {signal?:AbortSignal}): Promise<Record<string,unknown>>;
  /** A maintainer key (feedback-maintainer-write): move one item to accepted (spec_ref ANYM-n required), declined or duplicate (duplicate_of, or spec_ref). Compare-and-set on the status and status_changed_at export_feedback_metadata showed (null if it never changed): a lost race is version_conflict and nothing is written. Idempotent by request_id; URLs and file paths are stripped from note. */
  setFeedbackTriage(args: {feedback_id:string; status:'accepted'|'declined'|'duplicate'; expected_status:string; expected_changed_at:string|null; request_id:string; spec_ref?:string|null; duplicate_of?:string|null; note?:string|null}, options?: {signal?:AbortSignal}): Promise<Record<string,unknown>>;
}
