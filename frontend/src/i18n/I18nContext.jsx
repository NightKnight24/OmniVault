import React, { createContext, useContext, useEffect, useState, useCallback } from 'react';
import { fetchPreferences, savePreferences } from '../services/api';
import { resolveLanguageCode, TRANSLATIONS } from './translations';

const I18nContext = createContext({
  languagePref: 'auto',
  resolvedLang: 'en',
  setLanguagePref: async () => {},
  t: (key, vars) => key,
});

export function I18nProvider({ children }) {
  const [languagePref, setLanguagePrefState] = useState(() => {
    try {
      return localStorage.getItem('omnivault_ui_language') || 'auto';
    } catch {
      return 'auto';
    }
  });

  useEffect(() => {
    fetchPreferences()
      .then((res) => {
        if (res?.ui_language) {
          setLanguagePrefState(res.ui_language);
          try {
            localStorage.setItem('omnivault_ui_language', res.ui_language);
          } catch {}
        }
      })
      .catch(() => {});
  }, []);

  const resolvedLang = resolveLanguageCode(languagePref);

  const setLanguagePref = useCallback(async (nextLang) => {
    const clean = String(nextLang || 'auto').trim().toLowerCase();
    setLanguagePrefState(clean);
    try {
      localStorage.setItem('omnivault_ui_language', clean);
    } catch {}
    try {
      await savePreferences({ ui_language: clean });
    } catch {}
  }, []);

  const t = useCallback(
    (key, vars = {}) => {
      const dict = TRANSLATIONS[resolvedLang] || TRANSLATIONS.en;
      let str = dict[key] || TRANSLATIONS.en[key] || key;
      for (const [k, v] of Object.entries(vars)) {
        str = str.replaceAll(`{${k}}`, String(v));
      }
      return str;
    },
    [resolvedLang]
  );

  return (
    <I18nContext.Provider value={{ languagePref, resolvedLang, setLanguagePref, t }}>
      {children}
    </I18nContext.Provider>
  );
}

export function useI18n() {
  return useContext(I18nContext);
}
