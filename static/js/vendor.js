/**
 * vendor.js - Bundled third-party libraries
 * Loaded async after main app
 */

// ============ marked.js (minimal) ============
// Using a lightweight markdown parser
const marked = (function() {
  'use strict';
  
  const defaults = {
    breaks: true,
    gfm: true,
    headerIds: false,
    mangle: false
  };
  
  const block = {
    newline: /^\n+/,
    code: /^ {4}[^\n]+\n(?: {4}[^\n]+\n)*/,
    fences: /^ {0,3}([`~]{3,})([^\n]*)\n([\s\S]*?)\n {0,3}\1[ \t]*$/,
    heading: /^ {0,3}(#{1,6}) +([^\n]+)\n+/,
    hr: /^ {0,3}(?:[-*_]){3,}[ \t]*$/,
    blockquote: /^ {0,3}>[ \t]?([^\n]*)$/gm,
    list: /^ {0,3}(?:[*+-]|\d+\.)[ \t]+[^\n]+$/gm,
    html: /^ {0,3}(?:<[^>]+>|<!--[\s\S]*?-->)/,
    def: /^ {0,3}\[([^\]]+)\]:[ \t]*<?([^>]+)>?(?:[ \t]+["(]([^")]+)[")])?$/,
    table: /^ {0,3}\|?.+\|.+\n {0,3}\|?[ \t]*:?[-:]+[ \t]*:?[ \t]*\|.+\n(?: {0,3}\|?.+\|.+\n)*/,
    lheading: /^([^\n]+)\n {0,3}(=+|-+)[ \t]*$/,
    paragraph: /^([^\n]+(?:\n[^\n]+)*)\n+/,
    text: /^[^\n]+$/
  };
  
  const inline = {
    escape: /^\\([!"#$%&'()*+,\-./:;<=>?@[\\\]^_`{|}~])/,
    autolink: /^<(?:[a-zA-Z][a-zA-Z0-9+.-]*:\/\/|mailto:)[^\s<>]+>/,
    url: /^(?:https?:\/\/|www\.)[^\s<>]+/,
    tag: /^<([a-zA-Z][a-zA-Z0-9]*)(?:\s+[^>]*)?>([\s\S]*?)<\/\1>/,
    link: /^\[([^\]]+)\]\(([^)]+)\)/,
    reflink: /^\[([^\]]+)\]\[([^\]]*)\]/,
    strong: /^\*\*([^\*]+)\*\*/,
    em: /^\*([^\*]+)\*/,
    code: /^`([^`]+)`/,
    br: /^ {2,}\n/,
    del: /^~~([^~]+)~~/,
    emoji: /^:([a-z0-9_+-]+):/,
    text: /^[^\\`*_\[\]<!]+/
  };
  
  function parseInline(text) {
    const tokens = [];
    while (text) {
      let matched = false;
      for (const [name, regex] of Object.entries(inline)) {
        const match = text.match(regex);
        if (match) {
          matched = true;
          if (name === 'text') {
            tokens.push({ type: 'text', text: match[0] });
          } else if (name === 'code') {
            tokens.push({ type: 'code', text: match[1] });
          } else if (name === 'strong') {
            tokens.push({ type: 'strong', text: match[1] });
          } else if (name === 'em') {
            tokens.push({ type: 'em', text: match[1] });
          } else if (name === 'link') {
            tokens.push({ type: 'link', href: match[2], text: match[1] });
          } else if (name === 'url' || name === 'autolink') {
            tokens.push({ type: 'link', href: match[0].startsWith('www.') ? 'http://' + match[0] : match[0], text: match[0] });
          } else if (name === 'br') {
            tokens.push({ type: 'br' });
          } else if (name === 'del') {
            tokens.push({ type: 'del', text: match[1] });
          } else if (name === 'tag') {
            tokens.push({ type: 'html', html: match[0] });
          }
          text = text.slice(match[0].length);
          break;
        }
      }
      if (!matched) {
        tokens.push({ type: 'text', text: text[0] });
        text = text.slice(1);
      }
    }
    return tokens;
  }
  
  function renderInline(tokens) {
    return tokens.map(t => {
      switch (t.type) {
        case 'text': return escapeHtml(t.text);
        case 'code': return '<code>' + escapeHtml(t.text) + '</code>';
        case 'strong': return '<strong>' + renderInline(parseInline(t.text)) + '</strong>';
        case 'em': return '<em>' + renderInline(parseInline(t.text)) + '</em>';
        case 'link': return '<a href="' + escapeHtml(t.href) + '" target="_blank" rel="noopener">' + renderInline(parseInline(t.text)) + '</a>';
        case 'br': return '<br>';
        case 'del': return '<del>' + renderInline(parseInline(t.text)) + '</del>';
        case 'html': return t.html;
        default: return '';
      }
    }).join('');
  }
  
  function parseBlock(text) {
    const tokens = [];
    while (text) {
      let matched = false;
      for (const [name, regex] of Object.entries(block)) {
        const match = text.match(regex);
        if (match) {
          matched = true;
          if (name === 'code' || name === 'fences') {
            const lang = match[2] ? match[2].trim() : '';
            const code = match[3] || match[0].replace(/^ {4}/gm, '').trim();
            tokens.push({ type: 'code', lang, text: code });
          } else if (name === 'heading') {
            tokens.push({ type: 'heading', depth: match[1].length, text: match[2] });
          } else if (name === 'hr') {
            tokens.push({ type: 'hr' });
          } else if (name === 'blockquote') {
            const content = match[0].replace(/^ {0,3}>[ \t]?/gm, '');
            tokens.push({ type: 'blockquote', text: content });
          } else if (name === 'list') {
            const items = match[0].split('\n').filter(Boolean).map(line => ({
              text: line.replace(/^ {0,3}(?:[*+-]|\d+\.)[ \t]+/, '')
            }));
            tokens.push({ type: 'list', items });
          } else if (name === 'table') {
            const rows = match[0].trim().split('\n');
            const header = rows[0].split('|').map(c => c.trim()).filter(Boolean);
            const align = rows[1].split('|').map(c => {
              const t = c.trim();
              if (t.startsWith(':') && t.endsWith(':')) return 'center';
              if (t.endsWith(':')) return 'right';
              return 'left';
            }).filter(Boolean);
            const body = rows.slice(2).map(r => r.split('|').map(c => c.trim()).filter(Boolean));
            tokens.push({ type: 'table', header, align, body });
          } else if (name === 'lheading') {
            tokens.push({ type: 'heading', depth: match[2][0] === '=' ? 1 : 2, text: match[1] });
          } else if (name === 'paragraph' || name === 'text') {
            tokens.push({ type: 'paragraph', text: match[1] || match[0] });
          }
          text = text.slice(match[0].length);
          break;
        }
      }
      if (!matched) {
        text = text.slice(1);
      }
    }
    return tokens;
  }
  
  function render(tokens) {
    return tokens.map(t => {
      switch (t.type) {
        case 'code': 
          return '<pre><code class="language-' + escapeHtml(t.lang) + '">' + escapeHtml(t.text) + '</code></pre>';
        case 'heading':
          return '<h' + t.depth + '>' + renderInline(parseInline(t.text)) + '</h' + t.depth + '>';
        case 'hr': return '<hr>';
        case 'blockquote':
          return '<blockquote>' + render(parseBlock(t.text)) + '</blockquote>';
        case 'list':
          return '<ul>' + t.items.map(item => '<li>' + renderInline(parseInline(item.text)) + '</li>').join('') + '</ul>';
        case 'table':
          return '<table><thead><tr>' + t.header.map((h, i) => '<th style="text-align:' + t.align[i] + '">' + escapeHtml(h) + '</th>').join('') + '</tr></thead><tbody>' + t.body.map(row => '<tr>' + row.map((c, i) => '<td style="text-align:' + t.align[i] + '">' + escapeHtml(c) + '</td>').join('') + '</tr>').join('') + '</tbody></table>';
        case 'paragraph':
          return '<p>' + renderInline(parseInline(t.text)) + '</p>';
        default:
          return '';
      }
    }).join('');
  }
  
  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  }
  
  return function parse(markdown, options = {}) {
    const opts = { ...defaults, ...options };
    const tokens = parseBlock(markdown);
    return render(tokens);
  };
})();

// Make marked available globally for chat.js
window.marked = { parse: marked };

// ============ DOMPurify (minimal) ============
const DOMPurify = (function() {
  'use strict';
  
  const allowedTags = ['p','br','strong','em','u','s','del','code','pre','blockquote','ul','ol','li','h1','h2','h3','h4','h5','h6','a','img','table','thead','tbody','tr','th','td','hr','div','span','details','summary'];
  const allowedAttrs = ['href','src','alt','title','class','style','target','rel'];
  
  function sanitize(html) {
    // Very basic sanitization - in production use real DOMPurify
    return html
      .replace(/<script\b[^<]*(?:(?!<\/script>)<[^<]*)*<\/script>/gi, '')
      .replace(/on\w+\s*=\s*["'][^"']*["']/gi, '')
      .replace(/javascript:/gi, '');
  }
  
  return { sanitize };
})();

// Make available globally
window.DOMPurify = DOMPurify;

// ============ highlight.js (minimal) ============
const hljs = (function() {
  'use strict';
  
  const languages = {
    javascript: { keywords: 'function var let const if else for while return class new this super extends import export default from as async await try catch finally throw switch case break continue debugger delete do in instanceof typeof void yield', builtins: 'console log error warn info JSON Object Array String Number Math Date RegExp Promise Set Map WeakSet WeakMap Symbol Reflect Proxy Intl' },
    python: { keywords: 'def class if elif else for while try except finally raise import from as with lambda yield return break continue pass global nonlocal assert del in is not and or', builtins: 'print len range dict list tuple set str int float bool None True False open close read write' },
    rust: { keywords: 'fn let mut if else for while loop match struct enum impl trait mod use pub const static async await move ref Box Rc Arc Vec String Option Result Ok Err Some None' },
    go: { keywords: 'func var const if else for range switch case default break continue return go defer select chan struct interface map make new panic recover' },
    typescript: { keywords: 'interface type enum namespace declare module abstract implements private protected public readonly static async await' },
    json: {},
    html: {},
    css: {},
    bash: { keywords: 'if then else elif fi for while do done case esac function return exit break continue local export unset alias' }
  };
  
  function highlight(code, lang) {
    if (!lang || !languages[lang]) return escapeHtml(code);
    const langDef = languages[lang];
    let html = escapeHtml(code);
    
    // Highlight keywords
    const kwRegex = new RegExp('\\b(' + (langDef.keywords || '').split(' ').join('|') + ')\\b', 'g');
    html = html.replace(kwRegex, '<span class="hljs-keyword">$1</span>');
    
    // Highlight builtins
    const builtinRegex = new RegExp('\\b(' + (langDef.builtins || '').split(' ').join('|') + ')\\b', 'g');
    html = html.replace(builtinRegex, '<span class="hljs-built_in">$1</span>');
    
    // Highlight strings
    html = html.replace(/(["'`])(?:(?=(\\?))\2.)*?\1/g, '<span class="hljs-string">$&</span>');
    
    // Highlight comments
    html = html.replace(/(\/\/.*|\/\*[\s\S]*?\*\/)/g, '<span class="hljs-comment">$1</span>');
    
    // Highlight numbers
    html = html.replace(/\b\d+\.?\d*\b/g, '<span class="hljs-number">$&</span>');
    
    return html;
  }
  
  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  }
  
  return {
    highlightElement: (el) => {
      const lang = el.className.replace('language-', '');
      el.innerHTML = highlight(el.textContent, lang);
    },
    highlight: (code, lang) => ({ value: highlight(code, lang) })
  };
})();

window.hljs = hljs;

// ============ KaTeX (minimal stub) ============
const katex = {
  render: (tex, element) => {
    element.textContent = tex;
    element.className = 'katex-display';
  },
  renderToString: (tex) => '<span class="katex">' + tex + '</span>'
};

const renderMathInElement = (element, options = {}) => {
  // Find $...$ and $$...$$ and replace with katex
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  const textNodes = [];
  while (walker.nextNode()) textNodes.push(walker.currentNode);
  
  textNodes.forEach(node => {
    const text = node.textContent;
    if (text.includes('$')) {
      const span = document.createElement('span');
      span.innerHTML = text
        .replace(/\$\$([^$]+)\$\$/g, '<span class="katex-display">$1</span>')
        .replace(/\$([^$]+)\$/g, '<span class="katex">$1</span>');
      node.replaceWith(span);
    }
  });
};

window.katex = katex;
window.renderMathInElement = renderMathInElement;

// ============ Mermaid (minimal stub) ============
const mermaid = {
  initialize: () => {},
  render: async (id, text) => ({ svg: '<div class="mermaid-placeholder">Diagram: ' + text.slice(0,50) + '...</div>' })
};

window.mermaid = mermaid;

console.log('[vendor] Third-party libraries loaded');