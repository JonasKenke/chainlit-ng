import { createRequire } from 'node:module';
import { describe, expect, it } from 'vitest';

const load = createRequire(import.meta.url);
const katexPath = load.resolve('katex', {
  paths: [load.resolve('rehype-katex')]
});
const katex: { renderToString: (expression: string) => string } =
  load(katexPath);

describe('KaTeX security boundary', () => {
  it('does not honor trust inherited from Object.prototype', () => {
    const previous = Object.getOwnPropertyDescriptor(Object.prototype, 'trust');
    Object.defineProperty(Object.prototype, 'trust', {
      configurable: true,
      value: true
    });

    try {
      let html = '';
      try {
        html = katex.renderToString(
          String.raw`\href{javascript:alert(1)}{click}`
        );
      } catch (error) {
        // Patched KaTeX fails closed when inherited settings reach its
        // read-only Settings object instead of enabling trusted rendering.
        expect(error).toBeInstanceOf(TypeError);
      }

      if (html) {
        expect(html).toContain(String.raw`\href`);
      }
      expect(html).not.toContain('javascript:');
      expect(html).not.toContain('<a ');
    } finally {
      if (previous) {
        Object.defineProperty(Object.prototype, 'trust', previous);
      } else {
        Reflect.deleteProperty(Object.prototype, 'trust');
      }
    }
  });
});
