import '@testing-library/jest-dom/vitest';

/**
 * A connection that the server never answers. jsdom's own WebSocket would try the
 * page's address for real, and on Node 22 it throws where no test can catch it.
 */
class UnansweredWebSocket extends EventTarget {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;

  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  readyState = UnansweredWebSocket.CONNECTING;
  readonly url: string;

  constructor(url: string | URL) {
    super();
    this.url = String(url);
  }

  send(): void {
    throw new DOMException('Still in CONNECTING state.', 'InvalidStateError');
  }

  close(): void {
    this.readyState = UnansweredWebSocket.CLOSED;
  }
}

Object.defineProperty(globalThis, 'WebSocket', {
  value: UnansweredWebSocket,
  configurable: true,
  writable: true,
});
