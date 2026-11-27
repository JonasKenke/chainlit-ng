import { describe, expect, it } from 'vitest';

import { isEmbeddedWindow } from '../src/windowMessage';

describe('isEmbeddedWindow', () => {
  it('rejects a top-level window', () => {
    expect(
      isEmbeddedWindow({ hasFrameElement: false, parentIsSelf: true })
    ).toBe(false);
  });

  it('accepts a normal same-origin iframe', () => {
    expect(
      isEmbeddedWindow({ hasFrameElement: true, parentIsSelf: false })
    ).toBe(true);
  });

  it('accepts an iframe whose parent points at the same window', () => {
    // Cypress' AUT iframe reports window.parent === window.
    expect(
      isEmbeddedWindow({ hasFrameElement: true, parentIsSelf: true })
    ).toBe(true);
  });

  it('accepts a cross-origin iframe without a readable frame element', () => {
    expect(
      isEmbeddedWindow({ hasFrameElement: false, parentIsSelf: false })
    ).toBe(true);
  });
});
