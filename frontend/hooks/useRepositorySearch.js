import { useState } from 'react';
import api from '../api';

export function useRepositorySearch() {
  const [repositoryQuery, setRepositoryQuery] = useState('');
  const [repositorySearchMode, setRepositorySearchMode] = useState('hybrid');
  const [repositorySearch, setRepositorySearch] = useState(null);

  const submitSearch = async (event) => {
    event.preventDefault();
    setRepositorySearch({ status: 'searching', matches: [] });
    try {
      const { data } = await api.post('/intelligence/inventory/search', {
        query: repositoryQuery,
        mode: repositorySearchMode,
        limit: 25,
      });
      setRepositorySearch({ status: 'complete', ...data });
    } catch (error) {
      const detail = error.response?.data?.detail;
      setRepositorySearch({
        status: 'error',
        message: typeof detail === 'string' ? detail : 'Repository source search failed.',
        matches: [],
      });
    }
  };

  const clearSearch = () => setRepositorySearch(null);
  const restartSearch = () => {
    setRepositoryQuery('');
    setRepositorySearch(null);
  };

  return {
    repositoryQuery,
    setRepositoryQuery,
    repositorySearchMode,
    setRepositorySearchMode,
    repositorySearch,
    submitSearch,
    clearSearch,
    restartSearch,
  };
}
