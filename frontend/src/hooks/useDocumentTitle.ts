import { useEffect } from 'react';
import { BRAND } from '@/lib/brand';

/** Sets document.title to "<title> · <brand>" (or just the brand); restores on unmount. */
export function useDocumentTitle(title?: string): void {
  useEffect(() => {
    const previous = document.title;
    document.title = title ? `${title} · ${BRAND.name}` : BRAND.name;
    return () => {
      document.title = previous;
    };
  }, [title]);
}

export default useDocumentTitle;
