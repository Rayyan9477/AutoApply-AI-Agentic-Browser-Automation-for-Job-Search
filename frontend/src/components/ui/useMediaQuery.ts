import { useEffect, useState } from 'react';

function supported(): boolean {
  return typeof window !== 'undefined' && typeof window.matchMedia === 'function';
}

/** Reactive window.matchMedia. Returns false where matchMedia is unavailable (jsdom). */
export function useMediaQuery(query: string): boolean {
  const [matches, setMatches] = useState<boolean>(() => (supported() ? window.matchMedia(query).matches : false));

  useEffect(() => {
    if (!supported()) {
      setMatches(false);
      return undefined;
    }
    const mql = window.matchMedia(query);
    const onChange = (e: MediaQueryListEvent): void => setMatches(e.matches);
    setMatches(mql.matches);
    mql.addEventListener('change', onChange);
    return () => mql.removeEventListener('change', onChange);
  }, [query]);

  return matches;
}

export default useMediaQuery;
