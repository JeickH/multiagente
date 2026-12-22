/**
 * Tema claro / oscuro de la app privada.
 *
 * Es una preferencia de interfaz, no sesión (regla #7): vive bajo el prefijo
 * `gloma.pref.` como el resto de `lib/preferencias.ts`.
 *
 * `sistema` (el default) sigue al sistema operativo. El valor efectivo queda en
 * `<html data-tema="claro|oscuro">`, que es lo que lee `styles/tema.css`. El
 * mismo cálculo corre antes de pintar en `_document.tsx` (`SCRIPT_TEMA`), para
 * que una pantalla oscura no parpadee en blanco al cargar.
 */

export type Tema = 'claro' | 'oscuro' | 'sistema';

const CLAVE = 'gloma.pref.tema';

export function leerTema(): Tema {
  if (typeof window === 'undefined') return 'sistema';
  try {
    const v = window.localStorage.getItem(CLAVE);
    return v === 'claro' || v === 'oscuro' ? v : 'sistema';
  } catch {
    return 'sistema';
  }
}

export function temaEfectivo(t: Tema): 'claro' | 'oscuro' {
  if (t !== 'sistema') return t;
  if (typeof window === 'undefined' || !window.matchMedia) return 'claro';
  return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'oscuro' : 'claro';
}

export function aplicarTema(t: Tema): void {
  if (typeof document === 'undefined') return;
  document.documentElement.dataset.tema = temaEfectivo(t);
}

export function guardarTema(t: Tema): void {
  try {
    if (t === 'sistema') window.localStorage.removeItem(CLAVE);
    else window.localStorage.setItem(CLAVE, t);
  } catch {
    // no-op: el tema dura lo que la pestaña.
  }
  aplicarTema(t);
}

/** Lo mismo que `leerTema` + `aplicarTema`, en una línea para el `<head>`. */
export const SCRIPT_TEMA = `try{var t=localStorage.getItem('${CLAVE}');if(t!=='claro'&&t!=='oscuro'){t=window.matchMedia&&matchMedia('(prefers-color-scheme: dark)').matches?'oscuro':'claro'}document.documentElement.dataset.tema=t}catch(e){}`;
