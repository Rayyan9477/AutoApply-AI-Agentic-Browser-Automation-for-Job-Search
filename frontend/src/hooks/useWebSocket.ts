import { useEffect, useRef, useCallback, useState } from 'react';

import { authService } from '@/services/authService';
import { useAuthStore } from '@/store/useAuthStore';

/** Keepalive cadence; well under CloudFront's 10 minute idle timeout (server replies pong). */
const PING_INTERVAL_MS = 25_000;

/** Shape of a WebSocket event message from the backend. */
export interface WSMessage {
  type: string;
  payload: Record<string, unknown>;
}

interface UseWebSocketOptions {
  /** Whether to automatically connect. Defaults to true. */
  autoConnect?: boolean;
  /** Reconnection delay in milliseconds. Defaults to 3000. */
  reconnectDelay?: number;
  /** Maximum reconnection attempts. Defaults to 10. */
  maxRetries?: number;
  /** Called synchronously for EVERY parsed frame (lastMessage can coalesce back-to-back ones). */
  onMessage?: (message: WSMessage) => void;
}

interface UseWebSocketReturn {
  connected: boolean;
  lastMessage: WSMessage | null;
  send: (message: WSMessage) => void;
  connect: () => void;
  disconnect: () => void;
}

/**
 * Hook that manages a WebSocket connection to the backend.
 * Automatically reconnects on disconnect with exponential backoff.
 */
export function useWebSocket(
  url = '/ws',
  options: UseWebSocketOptions = {},
): UseWebSocketReturn {
  const { autoConnect = true, reconnectDelay = 3000, maxRetries = 10, onMessage } = options;
  // Latest subscriber without making `connect` (and thus the socket) depend on its identity.
  const onMessageRef = useRef(onMessage);
  onMessageRef.current = onMessage;

  const wsRef = useRef<WebSocket | null>(null);
  const retriesRef = useRef(0);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pingTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);

  const [connected, setConnected] = useState(false);
  const [lastMessage, setLastMessage] = useState<WSMessage | null>(null);

  const clearReconnectTimer = useCallback(() => {
    if (reconnectTimerRef.current) {
      clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }
  }, []);

  const clearPingTimer = useCallback(() => {
    if (pingTimerRef.current) {
      clearInterval(pingTimerRef.current);
      pingTimerRef.current = null;
    }
  }, []);

  // Bumped on every connect/disconnect; async work and socket handlers compare against it.
  const generationRef = useRef(0);

  const disconnect = useCallback(() => {
    generationRef.current += 1;
    clearReconnectTimer();
    clearPingTimer();
    if (wsRef.current) {
      wsRef.current.close(1000, 'Client disconnect');
      wsRef.current = null;
    }
    setConnected(false);
  }, [clearReconnectTimer, clearPingTimer]);

  const connect = useCallback(async () => {
    disconnect();
    const generation = generationRef.current;

    // The WebSocket handshake is authenticated with a short-lived ticket. Only
    // connect when authenticated; if the ticket cannot be fetched, stay disconnected.
    if (!useAuthStore.getState().token) {
      return;
    }
    let ticket: string;
    try {
      ticket = await authService.getWsTicket();
    } catch {
      // A failed ticket fetch (e.g. a blip during a reconnect) retries with the same backoff.
      if (generation === generationRef.current && retriesRef.current < maxRetries) {
        const delay = reconnectDelay * Math.pow(2, retriesRef.current);
        retriesRef.current += 1;
        reconnectTimerRef.current = setTimeout(connect, delay);
      }
      return;
    }
    // Superseded or unmounted while the ticket was in flight: do not open a socket.
    if (generation !== generationRef.current) return;

    const envWsUrl = import.meta.env.VITE_WS_URL as string | undefined;
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const base = envWsUrl
      ? envWsUrl
      : url.startsWith('ws')
        ? url
        : `${protocol}//${window.location.host}${url}`;
    const wsUrl = `${base}?ticket=${encodeURIComponent(ticket)}`;

    const ws = new WebSocket(wsUrl);
    wsRef.current = ws;

    const isCurrent = () => generation === generationRef.current && wsRef.current === ws;

    ws.onopen = () => {
      if (!isCurrent()) return;
      setConnected(true);
      retriesRef.current = 0;
      clearPingTimer();
      pingTimerRef.current = setInterval(() => {
        if (isCurrent() && ws.readyState === WebSocket.OPEN) ws.send('ping');
      }, PING_INTERVAL_MS);
    };

    ws.onmessage = (event: MessageEvent) => {
      if (!isCurrent()) return;
      let parsed: WSMessage;
      try {
        parsed = JSON.parse(String(event.data)) as WSMessage;
      } catch {
        return; // Ignore non-JSON messages
      }
      if (parsed.type === 'pong') return; // keepalive reply, not an app event
      onMessageRef.current?.(parsed);
      setLastMessage(parsed);
    };

    ws.onclose = (event) => {
      if (!isCurrent()) return;
      clearPingTimer();
      setConnected(false);
      if (event.code !== 1000 && retriesRef.current < maxRetries) {
        const delay = reconnectDelay * Math.pow(2, retriesRef.current);
        retriesRef.current += 1;
        reconnectTimerRef.current = setTimeout(connect, delay);
      }
    };

    ws.onerror = () => {
      ws.close();
    };
  }, [url, reconnectDelay, maxRetries, disconnect, clearPingTimer]);

  const send = useCallback((message: WSMessage) => {
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify(message));
    }
  }, []);

  useEffect(() => {
    if (autoConnect) {
      connect();
    }
    return () => {
      disconnect();
    };
  }, [autoConnect, connect, disconnect]);

  return { connected, lastMessage, send, connect, disconnect };
}
