import { useSessionPrincipal } from './authContext';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

/** The fetcher gets `background` for a read that a timer started, so that the read does not count as user activity. */
export function useApi<T>(fetcher: (signal: AbortSignal, background: boolean) => Promise<T>, deps: unknown[]) {
  const principal = useSessionPrincipal();
  const dataPrincipal = useRef(principal);
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(false);
  const [nonce, setNonce] = useState(0);
  const mountedRef = useRef(true);
  const requestIdRef = useRef(0);
  const backgroundRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const refetch = useCallback(() => {
    backgroundRef.current = false;
    setNonce((n) => n + 1);
  }, []);
  const refetchInBackground = useCallback(() => {
    backgroundRef.current = true;
    setNonce((n) => n + 1);
  }, []);

  const stableDeps = useMemo(() => [...deps, nonce, principal], [deps, nonce, principal]);

  useEffect(() => {
    const controller = new AbortController();
    const requestId = ++requestIdRef.current;
    // Only the read that the timer started is background work. A later filter change is not.
    const background = backgroundRef.current;
    backgroundRef.current = false;
    setLoading(true);
    setError(null);

    fetcher(controller.signal, background)
      .then((res) => {
        if (requestId !== requestIdRef.current || !mountedRef.current) return;
        if (controller.signal.aborted) return;
        dataPrincipal.current = principal;
        setData(res);
      })
      .catch((err) => {
        if (
          requestId !== requestIdRef.current
          || !mountedRef.current
          || controller.signal.aborted
        ) return;
        setError(err);
      })
      .finally(() => {
        if (requestId !== requestIdRef.current || !mountedRef.current) return;
        setLoading(false);
      });

    return () => {
      controller.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, stableDeps);

  return { data: dataPrincipal.current === principal ? data : null, error, loading, refetch, refetchInBackground };
}

/**
 * Read a list that has filters. `data` is only for the current query.
 *
 * useApi keeps the last successful response. After a filter change, those rows are wrong until the new
 * response arrives, and also after a failure and during its retry. Keep the same query object while the
 * filters do not change.
 */
export function useApiList<Q, T>(query: Q, read: (query: Q, signal: AbortSignal, background: boolean) => Promise<T>) {
  const { data: loaded, loading, error, refetch, refetchInBackground } = useApi(
    async (signal, background) => ({ query, page: await read(query, signal, background) }),
    [query],
  );
  const data = loaded?.query === query ? loaded.page : null;
  return { data, error, loading: loading || (!data && !error), refetch, refetchInBackground };
}
