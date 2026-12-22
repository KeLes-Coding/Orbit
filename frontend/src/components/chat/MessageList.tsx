import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react"
import type { CSSProperties } from "react"
import { ArrowDown } from "lucide-react"
import type { Message } from "@/api/types"
import { MessageBubble } from "./MessageBubble"

interface MessageListProps {
  messages: (Message & { paragraphs?: string[] })[]
  currentLeafMessageId?: string | null
  hasActiveRun?: boolean
  onRetry?: (messageId: string) => void
  onRegenerate?: (messageId: string) => void
  onEdit?: (messageId: string, newContent: string) => void
  onSwitchBranch?: (messageId: string) => void
  onFork?: (messageId: string) => void
  isSending?: boolean
}

export function MessageList({
  messages,
  currentLeafMessageId,
  hasActiveRun,
  onRetry,
  onRegenerate,
  onEdit,
  onSwitchBranch,
  onFork,
  isSending,
}: MessageListProps) {
  const containerRef = useRef<HTMLDivElement>(null)
  const scrollParentRef = useRef<HTMLElement | null>(null)
  const messageRefs = useRef<Map<string, HTMLDivElement>>(new Map())
  const isPinnedToBottomRef = useRef(true)
  const activeRoundIdRef = useRef<string | null>(null)
  const [activeRoundId, setActiveRoundId] = useState<string | null>(null)
  const [isPinnedToBottom, setIsPinnedToBottom] = useState(true)

  const rounds = useMemo(
    () =>
      messages
        .filter((message) => message.role === "user")
        .map((message, index) => ({
          id: message.id,
          index: index + 1,
          siblingIndex: message.sibling_index ?? 1,
          siblingCount: message.sibling_count ?? 1,
          preview: (message.content || "New message").replace(/\s+/g, " ").trim().slice(0, 150),
        })),
    [messages],
  )

  const latestMessage = messages[messages.length - 1]
  const latestMessageKey = latestMessage
    ? [
        latestMessage.id,
        latestMessage.status,
        latestMessage.content?.length ?? 0,
        latestMessage.reasoning_content?.length ?? 0,
        String(latestMessage.response_metadata?.reasoning_summary ?? "").length,
      ].join(":")
    : "empty"

  const getScrollParent = () => {
    if (scrollParentRef.current) return scrollParentRef.current
    scrollParentRef.current = containerRef.current?.closest<HTMLElement>(".chat-canvas") ?? null
    return scrollParentRef.current
  }

  const setPinned = (pinned: boolean) => {
    isPinnedToBottomRef.current = pinned
    setIsPinnedToBottom(pinned)
  }

  const scrollToBottom = () => {
    const el = getScrollParent()
    if (el) el.scrollTop = el.scrollHeight
  }

  const setActiveRound = (roundId: string | null) => {
    if (activeRoundIdRef.current === roundId) return
    activeRoundIdRef.current = roundId
    setActiveRoundId(roundId)
  }

  const updateActiveRound = () => {
    const scrollParent = getScrollParent()
    if (!scrollParent || rounds.length === 0) {
      setActiveRound(null)
      return
    }

    const parentTop = scrollParent.getBoundingClientRect().top
    const anchorLine = parentTop + 132
    let currentRoundId = rounds[0]?.id ?? null

    for (const round of rounds) {
      const node = messageRefs.current.get(round.id)
      if (!node) continue
      if (node.getBoundingClientRect().top <= anchorLine) {
        currentRoundId = round.id
      } else {
        break
      }
    }
    setActiveRound(currentRoundId)
  }

  const scrollToRound = (roundId: string) => {
    const scrollParent = getScrollParent()
    const target = messageRefs.current.get(roundId)
    if (!scrollParent || !target) return

    setPinned(false)
    const parentRect = scrollParent.getBoundingClientRect()
    const targetRect = target.getBoundingClientRect()
    scrollParent.scrollTo({
      top: scrollParent.scrollTop + targetRect.top - parentRect.top - 104,
      behavior: "auto",
    })
    setActiveRound(roundId)
  }

  useEffect(() => {
    const scrollParent = getScrollParent()
    if (!scrollParent) return
    const handleWheel = (event: WheelEvent) => {
      if (event.deltaY < 0 && scrollParent.scrollTop > 0 && !event.ctrlKey) setPinned(false)
    }
    const handleScroll = () => {
      const distance = scrollParent.scrollHeight - scrollParent.scrollTop - scrollParent.clientHeight
      setPinned(distance <= 1)
      updateActiveRound()
    }
    scrollParent.addEventListener("wheel", handleWheel, { passive: true })
    scrollParent.addEventListener("scroll", handleScroll, { passive: true })
    return () => {
      scrollParent.removeEventListener("wheel", handleWheel)
      scrollParent.removeEventListener("scroll", handleScroll)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rounds])

  useLayoutEffect(() => {
    if (isPinnedToBottomRef.current) scrollToBottom()
    updateActiveRound()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [latestMessageKey, messages.length])

  /* Check if a round separator should be shown between two messages */
  const shouldShowSeparator = (current: Message & { paragraphs?: string[] }, prev: Message & { paragraphs?: string[] } | null) => {
    if (!prev) return false
    if (current.role !== "user") return false
    return prev.role === "assistant"
  }

  const getRoundLabel = (roundIndex: number) => {
    return `Round ${roundIndex}`
  }

  return (
    <>
      {rounds.length > 1 && (
        <nav
          className="message-jump-nav"
          aria-label="Conversation rounds"
          style={{ "--message-jump-count": rounds.length } as CSSProperties}
        >
          <span className="message-jump-rail" aria-hidden="true" />
          {rounds.map((round) => (
            <button
              key={round.id}
              type="button"
              className={`message-jump${round.id === activeRoundId ? " active" : ""}`}
              aria-label={`Go to round ${round.index}: ${round.preview}`}
              onClick={() => scrollToRound(round.id)}
            >
              <span className="message-jump-index">{round.index}</span>
              {round.siblingCount > 1 && (
                <span className="message-jump-branch-count">
                  {round.siblingIndex}/{round.siblingCount}
                </span>
              )}
              <span className="message-jump-preview">{round.preview}</span>
            </button>
          ))}
        </nav>
      )}
      <div className="chat-stream" ref={containerRef}>
        {messages.map((message, idx) => {
          const prev = idx > 0 ? messages[idx - 1] : null
          const showSep = shouldShowSeparator(message, prev)
          const roundIdx = idx === 0
            ? 1
            : messages.slice(0, idx).filter((m) => m.role === "user").length + 1
          const regenerateMessageId =
            message.role === "user"
              ? messages.find(
                  (candidate) =>
                    candidate.role === "assistant" &&
                    candidate.parent_message_id === message.id &&
                    candidate.status !== "streaming",
                )?.id ?? null
              : null

          return (
            <div key={message.id}>
              {showSep && (
                <div className="round-separator" aria-hidden="true">
                  <span className="round-separator-label">
                    {getRoundLabel(roundIdx)}
                  </span>
                </div>
              )}
              <div
                className="message-anchor"
                ref={(node) => {
                  if (node) {
                    messageRefs.current.set(message.id, node)
                  } else {
                    messageRefs.current.delete(message.id)
                  }
                }}
              >
                <MessageBubble
                  message={message}
                  isCurrentBranchLeaf={message.id === currentLeafMessageId}
                  isCurrentBranchRunning={
                    message.id === currentLeafMessageId &&
                    message.status === "streaming" &&
                    !!hasActiveRun
                  }
                  onRetry={onRetry}
                  onRegenerate={onRegenerate}
                  regenerateMessageId={regenerateMessageId}
                  onEdit={onEdit}
                  onSwitchBranch={onSwitchBranch}
                  onFork={onFork}
                  actionsDisabled={false}
                />
              </div>
            </div>
          )
        })}
      </div>
      {!isPinnedToBottom && messages.length > 0 && (
        <button
          type="button"
          className="scroll-bottom-btn"
          aria-label="Scroll to bottom"
          onClick={() => {
            setPinned(true)
            scrollToBottom()
          }}
        >
          <ArrowDown className="h-4 w-4" />
        </button>
      )}
    </>
  )
}
