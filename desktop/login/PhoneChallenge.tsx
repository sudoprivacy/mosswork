import { useEffect, useRef } from 'react';

export type PhoneCaptcha = { provider: 'mock' | 'turnstile'; challenge_url?: string };

export function PhoneChallenge({config, onToken, title}: {
  config: PhoneCaptcha; onToken: (value: string) => void; title: string;
}) {
  const frame = useRef<HTMLIFrameElement>(null);
  useEffect(() => {
    if (config.provider === 'mock') {
      onToken('mock-ok');
      return () => onToken('');
    }
    if (!config.challenge_url) return;
    const origin = new URL(config.challenge_url).origin;
    function receive(event: MessageEvent) {
      if (event.origin === origin && event.source === frame.current?.contentWindow &&
          event.data?.type === 'mosswork-phone-challenge' && typeof event.data.token === 'string') {
        onToken(event.data.token);
      }
    }
    window.addEventListener('message', receive);
    return () => {
      window.removeEventListener('message', receive);
      onToken('');
    };
  }, [config, onToken]);
  return config.challenge_url ? <iframe ref={frame} src={config.challenge_url} title={title}
    sandbox="allow-scripts allow-same-origin" referrerPolicy="no-referrer"
    style={{border: 0, width: '100%', height: 90}}/> : null;
}

export function handoffToken(url: URL): string {
  const hash = url.hash.slice(1);
  return new URLSearchParams(hash).get('handoff_token') ||
    (/^ht_[\w-]+$/.test(hash) ? hash : url.searchParams.get('handoff_token') || '');
}

export function takeLaunchHandoff(): string {
  const url = new URL(location.href);
  const token = handoffToken(url);
  if (token) {
    url.searchParams.delete('handoff_token');
    url.hash = '';
    history.replaceState(history.state, '', url);
  }
  return token;
}
