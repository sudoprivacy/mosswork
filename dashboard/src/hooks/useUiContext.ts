import { useCallback, useLayoutEffect, useRef } from "react";
import { captureUiContext } from "../utils/uiContext";

/** Scope an action to this visible instance, including views kept mounted when hidden. */
export function useUiContext(view: string | null) {
  const scope = useRef<AbortController>();
  useLayoutEffect(() => {
    const instance = new AbortController();
    scope.current = instance;
    if (view === null) instance.abort();
    return () => instance.abort();
  }, [view]);
  return useCallback(() => captureUiContext(scope.current?.signal), []);
}
