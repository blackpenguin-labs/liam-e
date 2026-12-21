import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'

// Classes the Markdown renderer sets itself (for example `sr-only` on the footnote label
// heading) stay next to the answer classes instead of being replaced by them.
function answerClass(base: string, className?: string) {
  return className ? `${base} ${className}` : base
}

export function SafeMarkdown({ text }: { text: string }) {
  return <div className="le-answer"><Markdown skipHtml disallowedElements={['img']} unwrapDisallowed remarkPlugins={[remarkGfm]} urlTransform={url => {
    const trimmed = url.trim()
    return /^(?:https?:|mailto:)/iu.test(trimmed) ? trimmed : null
  }} components={{
    a: ({ node: _node, ...props }) => <a {...props} target="_blank" rel="noopener noreferrer" />,
    p: ({ node: _node, className, ...props }) => <p {...props} className={answerClass('le-answer-p', className)} />,
    h1: ({ node: _node, className, ...props }) => <h1 {...props} className={answerClass('le-answer-h', className)} />,
    h2: ({ node: _node, className, ...props }) => <h2 {...props} className={answerClass('le-answer-h', className)} />,
    h3: ({ node: _node, className, ...props }) => <h3 {...props} className={answerClass('le-answer-h', className)} />,
    // A wide table scrolls inside the answer instead of widening the page.
    table: ({ node: _node, ...props }) => <div className="le-answer-table"><table {...props} /></div>,
  }}>{text}</Markdown></div>
}
