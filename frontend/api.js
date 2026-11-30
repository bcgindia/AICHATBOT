import axios from 'axios';

// Centralize requests to the local FastAPI backend.
const api = axios.create({
  baseURL: import.meta.env.VITE_API_BASE_URL || "http://localhost:8000"
});

// Share the configured backend client across frontend modules.
export default api;