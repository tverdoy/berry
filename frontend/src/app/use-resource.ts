import { useCallback, useEffect, useRef, useState } from 'react';

import { errorMessage } from '../api/client';

export interface Resource<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
  reload: () => Promise<void>;
}

/**
 * Загружает данные с сервера и хранит состояние загрузки и ошибки.
 * deps определяет, когда данные нужно перечитать (например, смена workspace).
 */
export function useResource<T>(
  loader: () => Promise<T>,
  deps: readonly unknown[] = [],
): Resource<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const loaderRef = useRef(loader);
  useEffect(() => {
    loaderRef.current = loader;
  }, [loader]);

  const reload = useCallback(async () => {
    setLoading(true);
    try {
      const value = await loaderRef.current();
      setData(value);
      setError(null);
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setLoading(false);
    }
  }, []);

  const depsKey = JSON.stringify(deps);
  useEffect(() => {
    void reload();
  }, [reload, depsKey]);

  return { data, error, loading, reload };
}
