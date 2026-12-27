export type DmPolicy = 'pairing' | 'allowlist' | 'disabled'
export type ReplyToMode = 'off' | 'first' | 'all'
export type ChunkMode = 'length' | 'newline'

export type GroupPolicy = {
  requireMention: boolean
  allowUsers: string[]
  // Bot accounts that may ask in this channel, by explicit mention only.
  // Absent or empty: every bot is ignored.
  allowBots?: string[]
  // How many bot requests in a row one conversation runs before a person has
  // to post again. Absent: DEFAULT_MAX_BOT_TURNS.
  maxBotTurns?: number
}

export type PendingEntry = {
  senderId: string
  chatId: string
  username?: string
  createdAt: number
  expiresAt: number
  replies: number
}

export type Access = {
  dmPolicy: DmPolicy
  allowUsers: string[]
  channels: Record<string, GroupPolicy>
  pending: Record<string, PendingEntry>
  mentionPatterns?: string[]
  ackReaction?: string
  replyToMode?: ReplyToMode
  textChunkLimit?: number
  chunkMode?: ChunkMode
}

export type AttachmentMeta = {
  id: string
  name: string
  contentType?: string
  size: number
  url?: string
}

// An inbound attachment the relay downloaded (or failed to download) before a
// run, so the runner can hand the model a local path instead of a CDN URL.
export type LocalAttachment = {
  id: string
  name: string
  path?: string
  error?: string
}

export type QueuedMessage = {
  id: string
  chatId: string
  messageId: string
  userId: string
  user: string
  content: string
  createdAt: string
  receivedAt: string
  source: 'discord'
  attachments: AttachmentMeta[]
  status: 'pending' | 'handled'
  // Set when the author is an allowlisted bot account, not a person.
  authorIsBot?: boolean
}

export type StatePaths = {
  stateDir: string
  envFile: string
  accessFile: string
  approvedDir: string
  botPidFile: string
  inboxDir: string
  queueFile: string
  threadsFile: string
  botTurnsFile: string
  recentAttachmentsFile: string
}

export type ThreadMap = Record<string, string>

// Per conversation (channel or thread id): the bot requests accepted since a
// person last posted there.
export type BotTurnEntry = {
  // Message ids already counted, so a redelivered message is not counted twice.
  messageIds: string[]
  // The "limit reached" notice has been posted for this streak.
  notified: boolean
  updatedAt: number
}

export type BotTurnMap = Record<string, BotTurnEntry>

// The accepted attachments of one earlier message: where they are in the
// shared inbox (folder and file names the bridge made) and who sent them.
export type RecentAttachmentEntry = {
  messageId: string
  userId: string
  dir: string
  files: string[]
  at: number
}

// Per channel or thread id: the agy conversation the entries were given to.
// Entries are only ever handed to a run that resumes that same conversation.
export type RecentAttachments = {
  conversationId: string
  entries: RecentAttachmentEntry[]
}

export type RecentAttachmentMap = Record<string, RecentAttachments>
