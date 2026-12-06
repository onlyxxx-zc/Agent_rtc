import { Fragment, ReactNode } from 'react';
import styles from './index.module.less';

interface RichMessageTextProps {
  text: string;
  trailing?: ReactNode;
}

const INLINE_TOKEN_RE = /(\*\*[^*\n]+\*\*|`[^`\n]+`|https?:\/\/[^\s<>"'`]+)/g;
const URL_TRAILING_PUNCT_RE = /[),.;:!?，。；：！？、》）】」』]+$/;

function renderInline(line: string, keyPrefix: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let tokenIdx = 0;

  INLINE_TOKEN_RE.lastIndex = 0;
  while ((match = INLINE_TOKEN_RE.exec(line)) !== null) {
    const start = match.index;
    const raw = match[0];
    if (start > lastIndex) {
      nodes.push(
        <Fragment key={`${keyPrefix}-t-${tokenIdx++}`}>{line.slice(lastIndex, start)}</Fragment>
      );
    }

    if (raw.startsWith('**') && raw.endsWith('**') && raw.length > 4) {
      nodes.push(
        <strong key={`${keyPrefix}-b-${tokenIdx++}`} className={styles.strong}>
          {raw.slice(2, -2)}
        </strong>
      );
    } else if (raw.startsWith('`') && raw.endsWith('`') && raw.length > 2) {
      nodes.push(
        <code key={`${keyPrefix}-c-${tokenIdx++}`} className={styles.inlineCode}>
          {raw.slice(1, -1)}
        </code>
      );
    } else if (raw.startsWith('http://') || raw.startsWith('https://')) {
      const cleanedUrl = raw.replace(URL_TRAILING_PUNCT_RE, '');
      const tail = raw.slice(cleanedUrl.length);
      nodes.push(
        <a
          key={`${keyPrefix}-a-${tokenIdx++}`}
          href={cleanedUrl}
          target="_blank"
          rel="noopener noreferrer"
          className={styles.link}
        >
          {cleanedUrl}
        </a>
      );
      if (tail) {
        nodes.push(<Fragment key={`${keyPrefix}-p-${tokenIdx++}`}>{tail}</Fragment>);
      }
    } else {
      nodes.push(<Fragment key={`${keyPrefix}-r-${tokenIdx++}`}>{raw}</Fragment>);
    }

    lastIndex = start + raw.length;
  }

  if (lastIndex < line.length) {
    nodes.push(<Fragment key={`${keyPrefix}-end`}>{line.slice(lastIndex)}</Fragment>);
  }

  return nodes;
}

interface Block {
  type: 'paragraph' | 'ul' | 'ol';
  lines: string[];
}

function parseBlocks(text: string): Block[] {
  const normalized = text.replace(/\r\n/g, '\n');
  const rawLines = normalized.split('\n');
  const blocks: Block[] = [];

  const pushLine = (type: Block['type'], line: string) => {
    const last = blocks[blocks.length - 1];
    if (last && last.type === type) {
      last.lines.push(line);
    } else {
      blocks.push({ type, lines: [line] });
    }
  };

  let paragraphBuffer: string[] = [];
  const flushParagraph = () => {
    if (paragraphBuffer.length > 0) {
      blocks.push({ type: 'paragraph', lines: paragraphBuffer });
      paragraphBuffer = [];
    }
  };

  rawLines.forEach((rawLine) => {
    const trimmed = rawLine.trim();
    if (!trimmed) {
      flushParagraph();
      return;
    }
    const ulMatch = trimmed.match(/^[-*•]\s+(.+)$/);
    if (ulMatch) {
      flushParagraph();
      pushLine('ul', ulMatch[1]);
      return;
    }
    const olMatch = trimmed.match(/^\d+[.)、]\s+(.+)$/);
    if (olMatch) {
      flushParagraph();
      pushLine('ol', olMatch[1]);
      return;
    }
    paragraphBuffer.push(rawLine);
  });

  flushParagraph();
  return blocks;
}

export default function RichMessageText({ text, trailing }: RichMessageTextProps) {
  const blocks = parseBlocks(text);

  if (blocks.length === 0) {
    return trailing ? <span className={styles.root}>{trailing}</span> : null;
  }

  if (blocks.length === 1 && blocks[0].type === 'paragraph' && blocks[0].lines.length === 1) {
    return (
      <span className={styles.inlineRoot}>
        {renderInline(blocks[0].lines[0], 's0')}
        {trailing}
      </span>
    );
  }

  return (
    <div className={styles.root}>
      {blocks.map((block, bIdx) => {
        const isLastBlock = bIdx === blocks.length - 1;
        if (block.type === 'ul') {
          return (
            <ul key={`b-${bIdx}`} className={styles.list}>
              {block.lines.map((item, lIdx) => (
                <li key={`li-${lIdx}`} className={styles.listItem}>
                  {renderInline(item, `u-${bIdx}-${lIdx}`)}
                  {isLastBlock && lIdx === block.lines.length - 1 && trailing}
                </li>
              ))}
            </ul>
          );
        }
        if (block.type === 'ol') {
          return (
            <ol key={`b-${bIdx}`} className={`${styles.list} ${styles.orderedList}`}>
              {block.lines.map((item, lIdx) => (
                <li key={`li-${lIdx}`} className={styles.listItem}>
                  {renderInline(item, `o-${bIdx}-${lIdx}`)}
                  {isLastBlock && lIdx === block.lines.length - 1 && trailing}
                </li>
              ))}
            </ol>
          );
        }
        return (
          <p key={`b-${bIdx}`} className={styles.paragraph}>
            {block.lines.map((line, lIdx) => (
              <Fragment key={`p-${lIdx}`}>
                {lIdx > 0 && <br />}
                {renderInline(line, `p-${bIdx}-${lIdx}`)}
              </Fragment>
            ))}
            {isLastBlock && trailing}
          </p>
        );
      })}
    </div>
  );
}
