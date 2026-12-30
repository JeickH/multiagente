import Image from 'next/image';
import Link from 'next/link';
import { useRouter } from 'next/router';
import { useEffect, useState } from 'react';
import { guardarBooleano, leerBooleano } from '../lib/preferencias';
import { Tema, aplicarTema, guardarTema, leerTema } from '../lib/tema';
import IconoMenu, { NombreIcono } from './IconoMenu';
import { cerrarSesion, getToken } from '../lib/session';

const menu: { name: string; path: string; icon: NombreIcono }[] = [
  { name: 'Mensajes', path: '/mensajes', icon: 'mensajes' },
  { name: 'Campañas', path: '/campanas', icon: 'campanas' },
  { name: 'Bots', path: '/bots', icon: 'bots' },
  // Las llamadas por hacer a quien dejó la conversación a medias. Va en el
  // menú de siempre y no en los módulos internos: la ven todas las cuentas
  // del team, administrador y asesor por igual (pedido del CEO).
  { name: 'Agendamientos', path: '/agendamientos', icon: 'agendamientos' },
  { name: 'Mi Plan', path: '/usuario', icon: 'plan' },
];

// Sprint 21 #284/#288: módulos INTERNOS de Gloma, no del producto. Cada uno se
// muestra solo si el backend dice que ESTA sesión puede usarlo
// (`GET /<modulo>/access`), no adivinando por el correo: así el botón aparece
// únicamente en la cuenta donde funciona.
const MODULOS_INTERNOS: { name: string; path: string; icon: NombreIcono; access: string; reemplaza?: string }[] = [
  // Pagos NO es un módulo interno de Gloma sino del producto, pero usa el mismo
  // mecanismo por la misma razón: es de ADMINISTRADOR. Se muestra solo si el
  // backend dice que esta sesión puede usarlo (`/pagos/access`), en vez de
  // adivinar por el rol leyendo el JWT — del token solo se lee `exp` (regla 7).
  { name: 'Pagos', path: '/pagos', icon: 'pagos', access: '/api/pagos/access' },
  // Ventana de supervisión: los chats de las cuentas que administramos, en modo
  // lectura. Es de la cuenta de Gloma, no del producto; `/mensajes` sigue
  // siendo la bandeja de la cuenta propia y no cambia.
  { name: 'Conversaciones', path: '/conversaciones', icon: 'conversaciones', access: '/api/supervision/access' },
  { name: 'Citas', path: '/citas', icon: 'citas', access: '/api/citas/access' },
  // Sprint 32 #630: quiénes armaron una demo en glomacx.com/demo. «Demos web» y
  // no «Demos»: en /citas ya existe «Demos agendadas» (las reuniones de Lía).
  { name: 'Demos web', path: '/demos', icon: 'demos', access: '/api/admin/demos/access' },
  { name: 'Instagram', path: '/instagram', icon: 'instagram', access: '/api/instagram/access' },
  // Publicar videos en el TikTok de Gloma. Solo la cuenta de Gloma (pedido del
  // CEO, 2026-12-30); lo decide el backend en `/tiktok/access`.
  { name: 'TikTok', path: '/tiktok', icon: 'tiktok', access: '/api/tiktok/access' },
  // Sprint "Ayuda a Cali": panel de la cuenta `recuperatumascota@gmail.com`.
  // No es de Gloma sino de esa cuenta, y su `/access` lo resuelve así.
  { name: 'Mascotas', path: '/mascotas-panel', icon: 'mascotas', access: '/api/mascotas/access' },
  // Cuentas que venden por el chat: el bot cierra el pedido y lo escribe en la
  // hoja del equipo. `reemplaza` saca a Agendamientos del menú, porque esta
  // ventana ya trae las llamadas por hacer en su segunda mitad — dejar las dos
  // sería mandar al asesor a revisar dos pantallas para el mismo día.
  {
    name: 'Pedidos',
    path: '/pedidos',
    icon: 'pedidos',
    access: '/api/pedidos/access',
    reemplaza: '/agendamientos',
  },
  // Reporte semanal de conversaciones: lo tiene cada cuenta, pero solo el
  // owner (compara a las asesoras). El cron lo genera los lunes.
  { name: 'Reportes', path: '/reportes', icon: 'reportes', access: '/api/reportes-semanales/access' },
  // Métricas diarias de los anuncios de Meta. Por ahora solo la cuenta de
  // Gloma (pedido del CEO, 2026-12-20); el backend decide.
  { name: 'Anuncios Meta', path: '/anuncios', icon: 'anuncios', access: '/api/meta-ads/access' },
];

const PREF_CONTRAIDO = 'menu.contraido';

export default function Sidebar() {
  const router = useRouter();
  const [internos, setInternos] = useState<typeof MODULOS_INTERNOS>([]);
  // Arranca desplegado y lee la preferencia después de montar: leerla en el
  // primer render haría que el HTML del servidor y el del navegador no
  // coincidan (error de hidratación).
  const [contraido, setContraido] = useState(false);
  useEffect(() => setContraido(leerBooleano(PREF_CONTRAIDO, false)), []);
  const [tema, setTema] = useState<Tema>('sistema');
  useEffect(() => {
    const t = leerTema();
    setTema(t);
    aplicarTema(t);
    // En `sistema`, seguir al sistema operativo si cambia con la app abierta.
    const mq = window.matchMedia?.('(prefers-color-scheme: dark)');
    const alCambiar = () => leerTema() === 'sistema' && aplicarTema('sistema');
    mq?.addEventListener?.('change', alCambiar);
    return () => mq?.removeEventListener?.('change', alCambiar);
  }, []);
  // Un clic recorre claro → oscuro → sistema.
  const SIGUIENTE: Record<Tema, Tema> = { claro: 'oscuro', oscuro: 'sistema', sistema: 'claro' };
  const ETIQUETA_TEMA: Record<Tema, { icono: NombreIcono; texto: string }> = {
    claro: { icono: 'sol', texto: 'Tema claro' },
    oscuro: { icono: 'luna', texto: 'Tema oscuro' },
    sistema: { icono: 'sistema', texto: 'Tema del sistema' },
  };
  const cambiarTema = () => {
    const t = SIGUIENTE[tema];
    setTema(t);
    guardarTema(t);
  };
  const alternar = () => {
    setContraido((antes) => {
      guardarBooleano(PREF_CONTRAIDO, !antes);
      return !antes;
    });
  };

  useEffect(() => {
    let cancelado = false;
    const token = getToken();
    if (!token) return;

    const headers = { Authorization: `Bearer ${token}` };
    Promise.all(
      MODULOS_INTERNOS.map((m) =>
        fetch(m.access, { headers })
          .then((r) => (r.ok ? r.json() : null))
          .then((res) => Boolean(res?.allowed))
          // no-op: si falla, simplemente no se muestra ese módulo interno
          .catch(() => false)
      )
    ).then((permisos) => {
      if (!cancelado) setInternos(MODULOS_INTERNOS.filter((_, i) => permisos[i]));
    });

    return () => {
      cancelado = true;
    };
  }, []);

  // Un módulo interno puede declarar que `reemplaza` a uno del menú de siempre
  // (hoy: Pedidos sobre Agendamientos). Se filtra sólo cuando el backend dijo
  // que sí: si `/access` falla, la cuenta se queda con el menú de siempre en
  // vez de perder una ventana.
  const reemplazados = new Set(
    internos.map((m) => (m as { reemplaza?: string }).reemplaza).filter(Boolean),
  );
  const items = [...menu.filter((m) => !reemplazados.has(m.path)), ...internos];

  return (
    // `sticky top-0 h-screen` y NO `min-h-screen`: como flex item, un aside con
    // `min-h-screen` se estira a la altura del contenedor, y el contenedor crece
    // con el contenido. Con la altura clavada al viewport y `sticky`, se queda
    // quieto mientras la página baja.
    //
    // Cada opción es UNA fila (ícono pequeño + nombre) para que quepan todas
    // sin deslizar; `overflow-y-auto` queda solo de respaldo para ventanas
    // muy bajitas, para que «Salir» nunca quede inalcanzable.
    // Desplegado (w-52) empuja el contenido hacia el centro; contraído (w-16)
    // deja solo los íconos, con el nombre en el `title`.
    <aside
      className={`menu-lateral bg-gloma-brown text-white shrink-0 flex flex-col sticky top-0 h-screen overflow-y-auto overflow-x-hidden font-body transition-[width] duration-200 ${
        contraido ? 'w-16' : 'w-52'
      }`}
    >
      <div
        className={`flex items-center pt-4 pb-3 ${
          contraido ? 'flex-col gap-2 px-2' : 'justify-between pl-4 pr-2'
        }`}
      >
        <Image
          src="/gloma/logo_blancotrans.png"
          alt="Gloma"
          width={160}
          height={96}
          priority
          className={`object-contain w-auto ${contraido ? 'h-8' : 'h-10'}`}
        />
        <button
          type="button"
          onClick={alternar}
          aria-label={contraido ? 'Desplegar menú' : 'Contraer menú'}
          aria-expanded={!contraido}
          title={contraido ? 'Desplegar menú' : 'Contraer menú'}
          className="w-8 h-8 rounded-lg flex items-center justify-center text-gloma-rose-soft hover:text-white hover:bg-gloma-brown-dark transition-colors"
        >
          <IconoMenu nombre={contraido ? 'desplegar' : 'contraer'} className="w-4 h-4" />
        </button>
      </div>

      <nav className="flex flex-col gap-0.5 flex-1 px-2">
        {items.map((item) => {
          const activo = router.pathname === item.path;
          return (
            <Link href={item.path} key={item.name} legacyBehavior>
              <a
                title={item.name}
                aria-current={activo ? 'page' : undefined}
                className={`flex items-center gap-3 rounded-lg py-2 transition-colors ${
                  contraido ? 'justify-center px-0' : 'px-3'
                } ${
                  activo
                    ? 'bg-gloma-brown-dark text-white'
                    : 'text-gloma-rose-soft hover:text-white hover:bg-gloma-brown-dark/60'
                }`}
              >
                <IconoMenu nombre={item.icon} />
                {!contraido && (
                  <span className="text-sm font-medium truncate">{item.name}</span>
                )}
                {contraido && <span className="sr-only">{item.name}</span>}
              </a>
            </Link>
          );
        })}
      </nav>

      {/* Logout — botón, no link: "Salir" tiene que BORRAR el token. Cuando
          era un `<Link href="/login">` la sesión seguía viva en localStorage y
          al volver a la plataforma se abría de nuevo. */}
      <div className="px-2 pb-4 pt-2 mt-2 border-t border-gloma-brown-dark flex flex-col gap-0.5">
        <button
          type="button"
          onClick={cambiarTema}
          title={`${ETIQUETA_TEMA[tema].texto} · clic para cambiar`}
          className={`w-full flex items-center gap-3 rounded-lg py-2 text-gloma-rose-soft hover:text-white hover:bg-gloma-brown-dark/60 transition-colors ${
            contraido ? 'justify-center px-0' : 'px-3'
          }`}
        >
          <IconoMenu nombre={ETIQUETA_TEMA[tema].icono} />
          {contraido ? (
            <span className="sr-only">{ETIQUETA_TEMA[tema].texto}</span>
          ) : (
            <span className="text-sm font-medium">{ETIQUETA_TEMA[tema].texto}</span>
          )}
        </button>
        <button
          type="button"
          onClick={cerrarSesion}
          title="Salir"
          className={`w-full flex items-center gap-3 rounded-lg py-2 text-gloma-rose-soft hover:text-white hover:bg-gloma-brown-dark/60 transition-colors ${
            contraido ? 'justify-center px-0' : 'px-3'
          }`}
        >
          <IconoMenu nombre="salir" />
          {contraido ? (
            <span className="sr-only">Salir</span>
          ) : (
            <span className="text-sm font-medium">Salir</span>
          )}
        </button>
      </div>
    </aside>
  );
}
