/**
 * Íconos del menú lateral. Dibujados aquí (SVG en línea) en vez de emojis:
 * los emojis cambian de dibujo según el sistema operativo, no toman el color
 * del menú y no se ven igual en claro y en oscuro.
 *
 * Estilo único para todos: cuadrícula de 24 px, trazo de 1,75 px con puntas y
 * uniones redondeadas, sin relleno salvo puntos pequeños, y `currentColor`
 * para heredar el color del texto (activo, hover y tema oscuro gratis).
 * Un ícono nuevo se dibuja con esas mismas reglas.
 *
 * Los 12 del menú principal vienen de un mosaico generado en Google AI Studio
 * (21-dic-2026), recortado y sin fondo: `public/iconos/menu/<nombre>.png`,
 * blanco con transparencia. Se pintan como MÁSCARA con `currentColor`, no
 * como `<img>`: así siguen tomando el color del menú (activo, hover, tema
 * oscuro) igual que los SVG. Los demás (Mascotas, Pedidos, tema, salir,
 * flechas) no venían en el mosaico y siguen en SVG.
 */

const CON_IMAGEN = new Set<NombreIcono>([
  'mensajes', 'campanas', 'bots', 'agendamientos', 'plan', 'pagos',
  'conversaciones', 'citas', 'demos', 'instagram', 'reportes', 'anuncios',
]);

export type NombreIcono =
  | 'mensajes' | 'campanas' | 'bots' | 'agendamientos' | 'plan' | 'pagos'
  | 'conversaciones' | 'citas' | 'demos' | 'instagram' | 'tiktok' | 'mascotas' | 'pedidos'
  | 'reportes' | 'anuncios' | 'sol' | 'luna' | 'sistema' | 'salir'
  | 'contraer' | 'desplegar';

const TRAZOS: Record<NombreIcono, React.ReactNode> = {
  mensajes: (
    <>
      <path d="M4 6.5A2.5 2.5 0 0 1 6.5 4h11A2.5 2.5 0 0 1 20 6.5v7a2.5 2.5 0 0 1-2.5 2.5H11l-4.5 3.5V16A2.5 2.5 0 0 1 4 13.5z" />
      <path d="M8 8.5h8M8 11.5h5" />
    </>
  ),
  campanas: (
    <>
      <path d="M4 10v4a1 1 0 0 0 1 1h2.5l5.5 4V5L7.5 9H5a1 1 0 0 0-1 1z" />
      <path d="M16.5 9.2a4 4 0 0 1 0 5.6M19 6.7a7.5 7.5 0 0 1 0 10.6" />
    </>
  ),
  bots: (
    <>
      <rect x="5" y="8" width="14" height="11" rx="3" />
      <path d="M12 5.2V8M3 12.5v2.5M21 12.5v2.5M10 16h4" />
      <circle cx="12" cy="4.2" r="1" />
      <circle cx="9.5" cy="12.5" r="1.1" fill="currentColor" stroke="none" />
      <circle cx="14.5" cy="12.5" r="1.1" fill="currentColor" stroke="none" />
    </>
  ),
  agendamientos: (
    <>
      <path d="M5.8 5h2.1l1.2 3.4-1.7 1.2a10.5 10.5 0 0 0 4.9 4.9l1.2-1.7 3.4 1.2v2.1a1.9 1.9 0 0 1-1.9 1.9A13.9 13.9 0 0 1 3.9 6.9 1.9 1.9 0 0 1 5.8 5z" />
      <circle cx="17.5" cy="6.5" r="3.5" />
      <path d="M17.5 5v1.6l1 .8" />
    </>
  ),
  plan: (
    <>
      <circle cx="12" cy="8.5" r="3.5" />
      <path d="M5 19.5a7 7 0 0 1 14 0" />
    </>
  ),
  pagos: (
    <>
      <rect x="3" y="6" width="18" height="12" rx="2.5" />
      <path d="M3 10h18M7 14.5h3" />
    </>
  ),
  conversaciones: (
    <>
      <path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z" />
      <circle cx="12" cy="12" r="3" />
    </>
  ),
  citas: (
    <>
      <rect x="4" y="5.5" width="16" height="14" rx="2.5" />
      <path d="M4 10h16M8.5 3.5v4M15.5 3.5v4M9.5 14.6l1.8 1.8 3.4-3.4" />
    </>
  ),
  demos: (
    <>
      <rect x="3" y="4.5" width="18" height="15" rx="2.5" />
      <path d="M3 8.5h18M10.5 11.5v5l4.2-2.5z" />
    </>
  ),
  instagram: (
    <>
      <rect x="4" y="4" width="16" height="16" rx="4.5" />
      <circle cx="12" cy="12" r="3.5" />
      <circle cx="16.6" cy="7.4" r="0.9" fill="currentColor" stroke="none" />
    </>
  ),
  // Nota musical de TikTok, con el mismo trazo que los demás SVG.
  tiktok: (
    <>
      <path d="M13.5 4v10.5a3.5 3.5 0 1 1-3.5-3.5" />
      <path d="M13.5 4c.4 2.6 2.2 4.3 5 4.5" />
    </>
  ),
  mascotas: (
    <>
      <path d="M12 13.5c-2.6 0-4.5 2.3-4.5 4.2 0 1.3 1 1.8 2.1 1.8.9 0 1.5-.5 2.4-.5s1.5.5 2.4.5c1.1 0 2.1-.5 2.1-1.8 0-1.9-1.9-4.2-4.5-4.2z" />
      <circle cx="6.3" cy="10.6" r="1.6" />
      <circle cx="9.6" cy="6.8" r="1.7" />
      <circle cx="14.4" cy="6.8" r="1.7" />
      <circle cx="17.7" cy="10.6" r="1.6" />
    </>
  ),
  pedidos: (
    <>
      <path d="M6 3.5h12v17l-2-1.3-2 1.3-2-1.3-2 1.3-2-1.3-2 1.3z" />
      <path d="M9 8h6M9 11.5h6M9 15h3.5" />
    </>
  ),
  reportes: (
    <>
      <path d="M4 4v16h16" />
      <path d="M8.5 16v-4M12.5 16V8M16.5 16v-6" />
    </>
  ),
  anuncios: (
    <>
      <circle cx="11" cy="13" r="7.5" />
      <circle cx="11" cy="13" r="3.8" />
      <path d="M11 13l8-8M16 4.5h3.5V8" />
    </>
  ),
  sol: (
    <>
      <circle cx="12" cy="12" r="3.8" />
      <path d="M12 2.8v2M12 19.2v2M2.8 12h2M19.2 12h2M5.5 5.5l1.4 1.4M17.1 17.1l1.4 1.4M5.5 18.5l1.4-1.4M17.1 6.9l1.4-1.4" />
    </>
  ),
  luna: <path d="M19.5 14.5A7.5 7.5 0 1 1 9.5 4.5a6 6 0 0 0 10 10z" />,
  sistema: (
    <>
      <rect x="3" y="4.5" width="18" height="12" rx="2" />
      <path d="M8.5 20h7M12 16.5V20" />
    </>
  ),
  salir: (
    <>
      <path d="M10 4.5H6.5A2.5 2.5 0 0 0 4 7v10a2.5 2.5 0 0 0 2.5 2.5H10" />
      <path d="M15 8l4 4-4 4M19 12H9.5" />
    </>
  ),
  contraer: <path d="M12.5 6.5L7 12l5.5 5.5M18 6.5L12.5 12l5.5 5.5" />,
  desplegar: <path d="M6 6.5l5.5 5.5L6 17.5M11.5 6.5L17 12l-5.5 5.5" />,
};

export default function IconoMenu({
  nombre, className = 'w-5 h-5',
}: {
  nombre: NombreIcono;
  className?: string;
}) {
  if (CON_IMAGEN.has(nombre)) {
    const url = `url(/iconos/menu/${nombre}.png)`;
    return (
      <span
        aria-hidden="true"
        // Un poco más grande que el SVG: el trazo del mosaico es más fino.
        className={`${className === 'w-5 h-5' ? 'w-[22px] h-[22px]' : className} shrink-0 inline-block bg-current`}
        style={{
          WebkitMaskImage: url,
          maskImage: url,
          WebkitMaskSize: 'contain',
          maskSize: 'contain',
          WebkitMaskRepeat: 'no-repeat',
          maskRepeat: 'no-repeat',
          WebkitMaskPosition: 'center',
          maskPosition: 'center',
        }}
      />
    );
  }
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.75}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
      className={`${className} shrink-0`}
    >
      {TRAZOS[nombre]}
    </svg>
  );
}
