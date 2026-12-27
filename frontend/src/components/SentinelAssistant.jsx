import { useState, useEffect, useRef } from 'react';
import { API_BASE_URL, apiFetch, extractErrorMessage } from '../config';

const MAX_MESSAGE_CHARS = 500;

/**
 * Minimal, zero-HTML text renderer: parses paragraphs, bullet lists,
 * and inline `code` segments using pure React text nodes.
 */
function renderInlineCode(text) {
  if (!text) return null;
  const parts = String(text).split(/(`[^`]+`)/g);
  return parts.map((part, idx) => {
    if (part.startsWith('`') && part.endsWith('`') && part.length >= 2) {
      return (
        <code
          key={idx}
          className="px-1.5 py-0.5 mx-0.5 rounded bg-[#070B14] border border-[rgba(148,170,210,0.2)] font-mono text-[11px] text-[#FFB547] break-words"
        >
          {part.slice(1, -1)}
        </code>
      );
    }
    return <span key={idx}>{part}</span>;
  });
}

function SafeMessageContent({ text }) {
  if (!text) return null;
  const lines = String(text).split('\n');
  const blocks = [];
  let currentList = null;

  const flushList = () => {
    if (currentList) {
      blocks.push({ type: 'list', items: currentList });
      currentList = null;
    }
  };

  for (const rawLine of lines) {
    const trimmed = rawLine.trim();
    if (!trimmed) {
      flushList();
      continue;
    }

    const bulletMatch = trimmed.match(/^([•\-*]|\d+\.)\s+(.*)$/);
    if (bulletMatch) {
      if (!currentList) currentList = [];
      currentList.push(bulletMatch[2]);
    } else {
      flushList();
      blocks.push({ type: 'paragraph', text: trimmed });
    }
  }
  flushList();

  return (
    <div className="space-y-2.5 text-xs md:text-[13px] leading-relaxed text-[#EAF0FA] font-sans break-words">
      {blocks.map((block, bIdx) => {
        if (block.type === 'list') {
          return (
            <ul key={bIdx} className="space-y-1.5 pl-1">
              {block.items.map((item, iIdx) => (
                <li key={iIdx} className="flex items-start gap-2">
                  <span className="text-[#4FE3C1] font-mono select-none mt-0.5">•</span>
                  <span className="flex-1">{renderInlineCode(item)}</span>
                </li>
              ))}
            </ul>
          );
        }
        return (
          <p key={bIdx} className="m-0">
            {renderInlineCode(block.text)}
          </p>
        );
      })}
    </div>
  );
}

export default function SentinelAssistant({
  open,
  onOpen,
  onClose,
  prefillText,
  onClearPrefill,
  jobId = null,
  page = 'landing',
  assistantConfig = { assistant_enabled: false, assistant_mode: 'guide' },
  topReachablePackage = null
}) {
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [lastFailedMessages, setLastFailedMessages] = useState(null);
  const [activeMode, setActiveMode] = useState(assistantConfig?.assistant_mode || 'guide');
  const [rateNotice, setRateNotice] = useState('');
  const [copiedId, setCopiedId] = useState(null);

  const panelRef = useRef(null);
  const triggerRef = useRef(null);
  const inputRef = useRef(null);
  const threadEndRef = useRef(null);
  const previousFocusRef = useRef(null);

  // Keep activeMode synced with initial backend config until user interactions update it
  useEffect(() => {
    if (assistantConfig?.assistant_mode && messages.length === 0) {
      setActiveMode(assistantConfig.assistant_mode);
    }
  }, [assistantConfig?.assistant_mode, messages.length]);

  // Apply prefilled prompt when "Explain" button is clicked on a finding
  useEffect(() => {
    if (open && prefillText) {
      setInput(prefillText.slice(0, MAX_MESSAGE_CHARS));
      if (onClearPrefill) onClearPrefill();
      setTimeout(() => {
        if (inputRef.current) {
          inputRef.current.focus();
        }
      }, 30);
    }
  }, [open, prefillText, onClearPrefill]);

  // Scroll thread to bottom on new messages
  useEffect(() => {
    if (open && threadEndRef.current) {
      threadEndRef.current.scrollIntoView({ behavior: 'auto' });
    }
  }, [messages, loading, open]);

  // Manage focus trap and Escape key when open
  useEffect(() => {
    if (!open) return;

    previousFocusRef.current = document.activeElement;
    const focusTimer = setTimeout(() => {
      if (inputRef.current) {
        inputRef.current.focus();
      } else if (panelRef.current) {
        panelRef.current.focus();
      }
    }, 30);

    const handleKeyDown = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        onClose();
        return;
      }

      if (e.key === 'Tab' && panelRef.current) {
        const focusable = panelRef.current.querySelectorAll(
          'button:not([disabled]), textarea:not([disabled]), input:not([disabled]), [tabindex]:not([tabindex="-1"])'
        );
        if (focusable.length === 0) return;

        const firstEl = focusable[0];
        const lastEl = focusable[focusable.length - 1];

        if (e.shiftKey) {
          if (document.activeElement === firstEl || !panelRef.current.contains(document.activeElement)) {
            e.preventDefault();
            lastEl.focus();
          }
        } else {
          if (document.activeElement === lastEl || !panelRef.current.contains(document.activeElement)) {
            e.preventDefault();
            firstEl.focus();
          }
        }
      }
    };

    document.addEventListener('keydown', handleKeyDown);
    return () => {
      clearTimeout(focusTimer);
      document.removeEventListener('keydown', handleKeyDown);
      if (previousFocusRef.current && typeof previousFocusRef.current.focus === 'function') {
        previousFocusRef.current.focus();
      } else if (triggerRef.current) {
        triggerRef.current.focus();
      }
    };
  }, [open, onClose]);

  const suggestedChips =
    page === 'results'
      ? [
          'What should I fix first?',
          'Explain this report simply',
          ...(topReachablePackage ? [`Why is ${topReachablePackage} REACHABLE?`] : [])
        ]
      : ['What does this tool do?', 'What does UNKNOWN mean?', 'How do I add it to CI?'];

  const sendMessagesToApi = async (conversationMessages) => {
    setLoading(true);
    setError(null);
    setRateNotice('');
    setLastFailedMessages(null);

    try {
      const apiMessages = conversationMessages.slice(-6).map((m) => ({
        role: m.role,
        content: String(m.content).slice(0, MAX_MESSAGE_CHARS)
      }));

      const res = await apiFetch(`${API_BASE_URL}/api/assistant`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          job_id: jobId || null,
          page,
          messages: apiMessages
        })
      });

      if (res.status === 429) {
        const data429 = await res.json().catch(() => ({}));
        setActiveMode('guide');
        if (data429.detail) {
          setRateNotice(data429.detail);
        }
        if (data429.answer) {
          setMessages((prev) => [
            ...prev,
            {
              id: `asst-${Date.now()}`,
              role: 'assistant',
              content: data429.answer,
              mode: 'guide',
              used_tools: data429.used_tools || []
            }
          ]);
        } else {
          setError(data429.detail || 'Rate limit reached. Please try again in a minute.');
          setLastFailedMessages(conversationMessages);
        }
        return;
      }

      if (!res.ok) {
        const detail = await extractErrorMessage(res, 'Assistant request failed');
        throw new Error(detail);
      }

      const data = await res.json();
      if (data.mode) {
        setActiveMode(data.mode);
      }

      setMessages((prev) => [
        ...prev,
        {
          id: `asst-${Date.now()}`,
          role: 'assistant',
          content: data.answer || 'No answer available.',
          mode: data.mode || activeMode,
          used_tools: data.used_tools || []
        }
      ]);
    } catch (err) {
      setError(err.message || 'Could not reach Sentinel Assistant');
      setLastFailedMessages(conversationMessages);
    } finally {
      setLoading(false);
    }
  };

  const handleSubmitText = (textToSend) => {
    const trimmed = String(textToSend || '').trim();
    if (!trimmed || loading || trimmed.length > MAX_MESSAGE_CHARS) return;

    const userMsg = {
      id: `usr-${Date.now()}`,
      role: 'user',
      content: trimmed
    };

    const nextMessages = [...messages, userMsg];
    setMessages(nextMessages);
    if (textToSend === input) {
      setInput('');
    }
    sendMessagesToApi(nextMessages);
  };

  const handleFormSubmit = (e) => {
    e.preventDefault();
    handleSubmitText(input);
  };

  const handleCopyAnswer = async (msgId, text) => {
    try {
      await navigator.clipboard.writeText(text);
    } catch (_) {
      const ta = document.createElement('textarea');
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
    }
    setCopiedId(msgId);
    setTimeout(() => setCopiedId(null), 2000);
  };

  return (
    <>
      {/* Floating Bottom-Right Trigger Button */}
      {!open && (
        <button
          ref={triggerRef}
          type="button"
          onClick={onOpen}
          aria-haspopup="dialog"
          aria-expanded={open}
          className="fixed bottom-6 right-6 z-40 flex items-center gap-2.5 px-4 py-3 rounded-full bg-[#0B1220]/95 backdrop-blur-xl border border-[#FFB547]/50 text-[#EAF0FA] shadow-[0_8px_30px_rgba(0,0,0,0.75)] hover:border-[#FFB547] hover:bg-[#111C33] transition-all motion-reduce:transition-none cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#FFB547]"
        >
          <span
            className={`w-2 h-2 rounded-full ${
              activeMode === 'llm' ? 'bg-[#4FE3C1]' : 'bg-[#FFB547]'
            } animate-pulse motion-reduce:animate-none`}
          />
          <span className="font-mono text-xs font-semibold tracking-wide">Ask Sentinel</span>
          <span className="px-1.5 py-0.5 rounded text-[9px] font-mono font-bold uppercase bg-[#070B14] border border-[rgba(148,170,210,0.2)] text-[#9AA7BD]">
            {activeMode === 'llm' ? 'AI' : 'GUIDE'}
          </span>
        </button>
      )}

      {/* Drawer / Mobile Sheet Modal */}
      {open && (
        <div className="fixed inset-0 z-50 flex justify-end">
          {/* Desktop Backdrop */}
          <div
            className="hidden sm:block fixed inset-0 bg-[#070B14]/65 backdrop-blur-sm transition-opacity motion-reduce:transition-none"
            onClick={onClose}
            aria-hidden="true"
          />

          {/* Side Panel (Desktop) / Full-Height Sheet (Mobile 375px+) */}
          <section
            ref={panelRef}
            role="dialog"
            aria-modal="true"
            aria-labelledby="sentinel-assistant-title"
            tabIndex={-1}
            className="relative z-10 flex flex-col w-full h-[100dvh] sm:w-[440px] md:w-[460px] bg-[#0B1220] sm:border-l border-[rgba(148,170,210,0.25)] shadow-2xl focus:outline-none"
          >
            {/* Header */}
            <header className="px-5 py-4 bg-[#070B14] border-b border-[rgba(148,170,210,0.16)] shrink-0">
              <div className="flex items-center justify-between gap-3">
                <div className="flex items-center gap-2.5 min-w-0">
                  <div className="w-7 h-7 rounded-lg bg-[#FFB547]/15 border border-[#FFB547]/40 flex items-center justify-center text-[#FFB547] shrink-0">
                    <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path
                        strokeLinecap="round"
                        strokeLinejoin="round"
                        strokeWidth="2"
                        d="M9 12l2 2 4-4m5.618-4.016A11.955 11.955 0 0112 2.944a11.955 11.955 0 01-8.618 3.04A12.02 12.02 0 003 9c0 5.591 3.824 10.29 9 11.622 5.176-1.332 9-6.03 9-11.622 0-1.042-.133-2.052-.382-3.016z"
                      />
                    </svg>
                  </div>
                  <h2
                    id="sentinel-assistant-title"
                    className="text-base font-sans font-semibold text-[#EAF0FA] m-0 truncate"
                  >
                    Sentinel Assistant
                  </h2>
                  <span
                    className={`px-2 py-0.5 rounded text-[10px] font-mono font-bold uppercase shrink-0 ${
                      activeMode === 'llm'
                        ? 'bg-[#4FE3C1]/15 text-[#4FE3C1] border border-[#4FE3C1]/30'
                        : 'bg-[#FFB547]/15 text-[#FFB547] border border-[#FFB547]/30'
                    }`}
                  >
                    {activeMode === 'llm' ? 'AI' : 'GUIDE'}
                  </span>
                </div>

                <button
                  type="button"
                  onClick={onClose}
                  aria-label="Close Sentinel Assistant"
                  className="p-1.5 rounded-lg text-[#9AA7BD] hover:text-[#EAF0FA] hover:bg-[rgba(148,170,210,0.1)] transition-colors motion-reduce:transition-none cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#FFB547]"
                >
                  <svg className="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path strokeLinecap="round" strokeLinejoin="round" strokeWidth="2" d="M6 18L18 6M6 6l12 12" />
                  </svg>
                </button>
              </div>
              <p className="text-[11px] font-mono text-[#9AA7BD] mt-2 m-0">
                Sees only your scan report, not your source code.
              </p>
            </header>

            {/* Rate Limit / Info Notice */}
            {rateNotice && (
              <div
                role="status"
                className="px-4 py-2 bg-[#FFB547]/10 border-b border-[#FFB547]/30 text-[11px] font-mono text-[#FFB547] shrink-0"
              >
                {rateNotice}
              </div>
            )}

            {/* Contextual Suggested Chips */}
            <div className="px-4 py-3 bg-[#070B14]/60 border-b border-[rgba(148,170,210,0.12)] shrink-0">
              <div className="text-[10px] font-mono uppercase tracking-wider text-[#7A89A3] mb-2">
                Suggested questions
              </div>
              <div className="flex flex-wrap gap-1.5">
                {suggestedChips.map((chip) => (
                  <button
                    key={chip}
                    type="button"
                    disabled={loading}
                    onClick={() => handleSubmitText(chip)}
                    className="px-2.5 py-1.5 rounded-lg text-[11px] font-mono text-[#EAF0FA] bg-[#0B1220] border border-[rgba(148,170,210,0.2)] hover:border-[#FFB547] hover:text-[#FFB547] transition-colors motion-reduce:transition-none cursor-pointer disabled:opacity-50 text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#FFB547]"
                  >
                    {chip}
                  </button>
                ))}
              </div>
            </div>

            {/* Conversation Thread */}
            <div
              className="flex-1 overflow-y-auto p-4 space-y-4"
              aria-live="polite"
              aria-relevant="additions text"
            >
              {messages.length === 0 && !loading && (
                <div className="rounded-xl bg-[#070B14] border border-[rgba(148,170,210,0.14)] p-4 text-xs text-[#9AA7BD] font-sans leading-relaxed">
                  Ask me to explain reachability verdicts, typosquat matches, SPDX licenses, or what to prioritize in a report.
                  {jobId ? (
                    <span className="block mt-2 font-mono text-[11px] text-[#4FE3C1]">
                      Connected to scan job: {jobId.slice(0, 8)}
                    </span>
                  ) : null}
                </div>
              )}

              {messages.map((msg) => (
                <div
                  key={msg.id}
                  className={`flex flex-col ${msg.role === 'user' ? 'items-end' : 'items-start'}`}
                >
                  <div
                    className={`max-w-[92%] rounded-xl p-3.5 ${
                      msg.role === 'user'
                        ? 'bg-[#FFB547]/15 border border-[#FFB547]/35 text-[#EAF0FA]'
                        : 'bg-[#070B14] border border-[rgba(148,170,210,0.18)] text-[#EAF0FA]'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-4 mb-1.5">
                      <span className="text-[10px] font-mono uppercase tracking-wider text-[#7A89A3]">
                        {msg.role === 'user'
                          ? 'You'
                          : `Sentinel (${msg.mode === 'llm' ? 'AI' : 'GUIDE'})`}
                      </span>
                      {msg.role === 'assistant' && (
                        <button
                          type="button"
                          onClick={() => handleCopyAnswer(msg.id, msg.content)}
                          className="text-[10px] font-mono text-[#9AA7BD] hover:text-[#FFB547] transition-colors motion-reduce:transition-none cursor-pointer focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#FFB547]"
                        >
                          {copiedId === msg.id ? 'Copied' : 'Copy'}
                        </button>
                      )}
                    </div>

                    <SafeMessageContent text={msg.content} />

                    {msg.used_tools && msg.used_tools.length > 0 && (
                      <div className="mt-2.5 pt-2 border-t border-[rgba(148,170,210,0.1)] flex flex-wrap gap-1">
                        {msg.used_tools.map((t) => (
                          <span
                            key={t}
                            className="px-1.5 py-0.5 rounded bg-[#0B1220] text-[9px] font-mono text-[#7AA2FF] border border-[#7AA2FF]/20"
                          >
                            {t}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              ))}

              {loading && (
                <div className="flex items-start">
                  <div className="rounded-xl p-3.5 bg-[#070B14] border border-[rgba(148,170,210,0.18)] text-xs font-mono text-[#FFB547] flex items-center gap-2">
                    <span className="w-2 h-2 rounded-full bg-[#FFB547] animate-pulse motion-reduce:animate-none" />
                    <span>Reading report &amp; glossary...</span>
                  </div>
                </div>
              )}

              {error && (
                <div
                  role="alert"
                  className="rounded-xl p-3.5 bg-[#FF5A5F]/10 border border-[#FF5A5F]/35 text-xs font-mono text-[#FF5A5F] space-y-2"
                >
                  <p className="m-0">{error}</p>
                  {lastFailedMessages && (
                    <button
                      type="button"
                      onClick={() => sendMessagesToApi(lastFailedMessages)}
                      className="px-2.5 py-1 rounded bg-[#FF5A5F]/20 hover:bg-[#FF5A5F]/30 text-[#EAF0FA] border border-[#FF5A5F]/40 text-[11px] font-mono cursor-pointer focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#FF5A5F]"
                    >
                      Retry
                    </button>
                  )}
                </div>
              )}

              <div ref={threadEndRef} />
            </div>

            {/* Composer & Footer */}
            <form
              onSubmit={handleFormSubmit}
              className="p-4 bg-[#070B14] border-t border-[rgba(148,170,210,0.16)] shrink-0 space-y-2.5"
            >
              <div className="relative">
                <label htmlFor="sentinel-assistant-input" className="sr-only">
                  Ask Sentinel Assistant
                </label>
                <textarea
                  id="sentinel-assistant-input"
                  ref={inputRef}
                  rows={2}
                  maxLength={MAX_MESSAGE_CHARS}
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && !e.shiftKey) {
                      e.preventDefault();
                      handleSubmitText(input);
                    }
                  }}
                  placeholder={
                    activeMode === 'guide'
                      ? 'Guide mode answers the suggested questions. Add an API key for free-form questions.'
                      : 'Ask about findings, reachability, or licenses...'
                  }
                  className="w-full rounded-xl bg-[#0B1220] border border-[rgba(148,170,210,0.22)] focus:border-[#FFB547] px-3.5 py-2.5 text-xs md:text-sm text-[#EAF0FA] placeholder-[#7A89A3] font-sans resize-none focus:outline-none focus:ring-1 focus:ring-[#FFB547]"
                />
              </div>

              <div className="flex items-center justify-between gap-2">
                <span
                  className={`font-mono text-[10px] ${
                    input.length >= MAX_MESSAGE_CHARS ? 'text-[#FF5A5F]' : 'text-[#7A89A3]'
                  }`}
                >
                  {input.length} / {MAX_MESSAGE_CHARS}
                </span>

                <button
                  type="submit"
                  disabled={loading || !input.trim() || input.length > MAX_MESSAGE_CHARS}
                  className="px-4 py-1.5 rounded-lg bg-[#FFB547] hover:bg-[#FFC766] disabled:opacity-40 text-[#1A1206] font-mono text-xs font-semibold transition-colors motion-reduce:transition-none cursor-pointer disabled:cursor-not-allowed focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#FFB547]"
                >
                  Send
                </button>
              </div>

              <p className="text-[10px] font-mono text-[#7A89A3] text-center m-0 pt-1">
                AI can be wrong; verify before changing dependencies.
              </p>
            </form>
          </section>
        </div>
      )}
    </>
  );
}
