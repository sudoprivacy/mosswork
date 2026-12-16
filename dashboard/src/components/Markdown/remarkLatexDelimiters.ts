import type { CompileContext } from "mdast-util-from-markdown";
import { markdownLineEnding, markdownSpace } from "micromark-util-character";
import type { State, Token, Tokenizer } from "micromark-util-types";
import type {} from "remark-parse";
import type { Plugin } from "unified";

declare module "micromark-util-types" {
  interface TokenTypeMap {
    latexMath: "latexMath";
    latexMathBlock: "latexMathBlock";
    latexMathData: "latexMathData";
    latexMathLineEnding: "latexMathLineEnding";
  }
}

const backslash = "\\".charCodeAt(0);
const openParen = "(".charCodeAt(0);
const closeParen = ")".charCodeAt(0);
const openBracket = "[".charCodeAt(0);
const closeBracket = "]".charCodeAt(0);

function latexTokenizer(blockStarts?: Set<number>): Tokenizer {
  const block = blockStarts !== undefined;
  const mathToken = block ? "latexMathBlock" : "latexMath";

  return function (effects, ok, nok) {
    let closing: number;

    const finish: State = (code) => {
      effects.exit(mathToken);
      return ok(code);
    };

    const blockEnd: State = (code) => {
      if (code === null || markdownLineEnding(code)) return finish(code);
      if (!markdownSpace(code)) return nok(code);
      effects.enter("whitespace");
      return trailingSpace(code);
    };

    const trailingSpace: State = (code) => {
      if (markdownSpace(code)) {
        effects.consume(code);
        return trailingSpace;
      }
      effects.exit("whitespace");
      return blockEnd(code);
    };

    const afterBackslash: State = (code) => {
      if (code === closing) {
        effects.consume(code);
        effects.exit("latexMathData");
        return block ? blockEnd : finish;
      }
      if (code === backslash) {
        effects.consume(code);
        return inside;
      }
      return inside(code);
    };

    const inside: State = (code) => {
      if (code === null) return nok(code);
      if (markdownLineEnding(code)) {
        effects.exit("latexMathData");
        return lineStart(code);
      }
      effects.consume(code);
      return code === backslash ? afterBackslash : inside;
    };

    const lineStart: State = (code) => {
      if (code === null || (block && this.parser.lazy[this.now().line])) {
        return nok(code);
      }
      // Micromark needs a separate token at each line boundary.
      if (markdownLineEnding(code)) {
        effects.enter("latexMathLineEnding");
        effects.consume(code);
        effects.exit("latexMathLineEnding");
        return lineStart;
      }
      effects.enter("latexMathData");
      return inside(code);
    };

    const open: State = (code) => {
      if (code !== openBracket && (block || code !== openParen))
        return nok(code);
      closing = code === openParen ? closeParen : closeBracket;
      effects.consume(code);
      return block ? openingLineEnd : inside;
    };

    const openingLineEnd: State = (code) => {
      if (markdownSpace(code)) {
        effects.consume(code);
        return openingLineEnd;
      }
      if (!markdownLineEnding(code)) return nok(code);
      return inside(code);
    };

    return (code) => {
      if (blockStarts && !blockStarts.has(this.now().offset)) return nok(code);
      effects.enter(mathToken);
      effects.enter("latexMathData");
      effects.consume(code);
      return open;
    };
  };
}

function compileMath(this: CompileContext, token: Token) {
  const source = this.sliceSerialize(token).trimEnd();
  const value = source.slice(2, -2).trim();
  const block = token.type === "latexMathBlock";
  const mathClass = source[1] === "[" ? "math-display" : "math-inline";
  const data = {
    hName: block ? "div" : "code",
    hProperties: { className: [mathClass] },
    hChildren: [{ type: "text" as const, value }],
  };
  this.enter(
    block
      ? { type: "math", meta: null, value, data }
      : { type: "inlineMath", value, data },
    token,
  );
  this.exit(token);
}

// Parse before Markdown unescapes the delimiters or interprets TeX as markup.
export const remarkLatexDelimiters: Plugin = function () {
  const data = this.data();
  const blockStarts = new Set<number>();
  const parse = this.parser;
  if (parse) {
    this.parser = (document, file) => {
      blockStarts.clear();
      let opening: number | undefined;
      const source = document.replace(/^\uFEFF/, "");
      // Only a paired opener can suspend Markdown block parsing.
      for (const marker of source.matchAll(/\\\\|\\(\[|\])[ \t]*$/gm)) {
        if (marker[1] === "[") {
          opening = marker.index;
        } else if (marker[1] === "]" && opening !== undefined) {
          blockStarts.add(opening);
          opening = undefined;
        }
      }
      return parse(document, file);
    };
  }
  (data.micromarkExtensions ??= []).push({
    // Block parsing must see display math before setext headings and lists.
    flow: {
      [backslash]: { tokenize: latexTokenizer(blockStarts), concrete: true },
    },
    text: { [backslash]: { tokenize: latexTokenizer() } },
  });
  (data.fromMarkdownExtensions ??= []).push({
    exit: {
      latexMath: compileMath,
      latexMathBlock: compileMath,
    },
  });
};
