import { useCallback, useEffect, useState } from "react";
import { voiceApi, type ActiveVoice } from "../api/modules/voice";

let cachedActive: ActiveVoice | null = null;
let validUntil = 0;
let inflight: Promise<ActiveVoice> | null = null;

/** Read the cached voice config synchronously (no network). */
export function cachedActiveVoice(): ActiveVoice | null {
  return Date.now() < validUntil ? cachedActive : null;
}

export async function fetchActiveVoice(force = false): Promise<ActiveVoice> {
  const cached = cachedActiveVoice();
  if (!force && cached) return cached;
  if (!force && inflight) return inflight;
  const pending = voiceApi
    .getActive()
    .then((active) => {
      if (inflight === pending) {
        cachedActive = active;
        validUntil = Date.now() + 30_000;
      }
      return active;
    })
    .finally(() => {
      if (inflight === pending) inflight = null;
    });
  inflight = pending;
  return pending;
}

export function invalidateVoiceConfigCache() {
  cachedActive = null;
  inflight = null;
}

/** Pre-fetch the active voice config so `cachedActiveVoice()` returns it. */
export function prefetchVoiceConfig(): void {
  void fetchActiveVoice().catch(() => undefined);
}

export function useVoiceConfig() {
  const [active, setActive] = useState<ActiveVoice>({
    stt: "browser",
    tts: "browser",
  });
  const [loading, setLoading] = useState(true);

  const refresh = useCallback(async () => {
    setLoading(true);
    try {
      const next = await fetchActiveVoice(true);
      setActive(next);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  return { active, loading, refresh };
}
