const { getDefaultConfig } = require('expo/metro-config');

/** @type {import('expo/metro-config').MetroConfig} */
const config = getDefaultConfig(__dirname);

// Add support for .cjs files (required by Firebase 10+)
config.resolver.sourceExts.push('cjs');

// Firebase memakai dua build berbeda saat package exports aktif, sehingga
// registry komponennya ganda. Khusus modul Firebase, pakai resolusi klasik.
// Package exports tetap aktif untuk paket lain (`react-native/setup-env`).
const FIREBASE_MODULE = /^(firebase|@firebase\/)/;

const resolveRequest = config.resolver.resolveRequest;

config.resolver.resolveRequest = (context, moduleName, platform) => {
  if (FIREBASE_MODULE.test(moduleName)) {
    return context.resolveRequest(
      { ...context, unstable_enablePackageExports: false },
      moduleName,
      platform
    );
  }

  return resolveRequest
    ? resolveRequest(context, moduleName, platform)
    : context.resolveRequest(context, moduleName, platform);
};

module.exports = config;
