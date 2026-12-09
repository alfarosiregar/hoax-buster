import Constants from 'expo-constants';

// Alamat backend: EXPO_PUBLIC_API_URL bila ada, selain itu host dev server.
// Nilai "" dipakai versi web agar memakai origin nginx.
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
