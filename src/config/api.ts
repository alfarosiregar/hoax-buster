import Constants from 'expo-constants';

/**
 * Alamat backend FastAPI (RAG engine).
 *
 * Urutan prioritas:
 * 1. `EXPO_PUBLIC_API_URL` dari file .env (dipakai untuk build production,
 *    mis. `http://103.93.135.30:8080`). Jika diisi string kosong (""),
 *    aplikasi memakai origin yang sama — cocok untuk versi web yang
 *    diproxy nginx.
 * 2. IP mesin yang menjalankan `npx expo start` (mode development).
 */
function resolveApiBaseUrl(): string {
  const configuredUrl = process.env.EXPO_PUBLIC_API_URL;

  if (configuredUrl !== undefined) {
    return configuredUrl.replace(/\/+$/, '');
  }

  const debuggerHost = Constants.expoConfig?.hostUri;
  const localIp = debuggerHost ? debuggerHost.split(':')[0] : 'localhost';
  return `http://${localIp}:8080`;
}

export const API_BASE_URL = resolveApiBaseUrl();
