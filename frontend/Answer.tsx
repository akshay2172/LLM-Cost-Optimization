import Markdown from "react-markdown";
import gfm from "remark-gfm";
import math from "remark-math";
import katex from "rehype-katex";
import hljs from "highlight.js/lib/common";
import { Children, isValidElement, memo } from "react";
import { CopyText } from "./common";
import "highlight.js/styles/github-dark.css";
import "katex/dist/katex.min.css";
export default memo(function Answer({ text }: { text: string }) {
  return (
    <div className="markdown">
      <Markdown
        remarkPlugins={[gfm, math]}
        rehypePlugins={[[katex, { trust: false, maxSize: 10, maxExpand: 500 }]]}
        components={{
          img: ({ alt }) => <span>{alt}</span>,
          a: ({ href, children }) => (
            <a href={href} target="_blank" rel="noreferrer">
              {children}
            </a>
          ),
          table: ({ children }) => (
            <div className="scroll">
              <table>{children}</table>
            </div>
          ),
          pre: ({ children }) => {
            const child = Children.toArray(children)[0];
            if (
              !isValidElement<{ className?: string; children?: string }>(
                child,
              ) ||
              typeof child.props.children !== "string"
            )
              return <pre>{children}</pre>;
            const code = child.props.children.replace(/\n$/, "");
            const lang =
              child.props.className?.replace("language-", "") || "text";
            return (
              <div className="code">
                <div className="row">
                  {lang}
                  <CopyText label="Copy code" text={code} />
                </div>
                <pre>
                  {hljs.getLanguage(lang) ? (
                    <code
                      dangerouslySetInnerHTML={{
                        __html: hljs.highlight(code, { language: lang }).value,
                      }}
                    />
                  ) : (
                    <code>{code}</code>
                  )}
                </pre>
              </div>
            );
          },
        }}
      >
        {text}
      </Markdown>
    </div>
  );
});
