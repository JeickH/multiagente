import Head from 'next/head';
import Image from 'next/image';

/**
 * Términos y condiciones del servicio de Gloma (2026-12-30).
 *
 * Las condiciones comerciales salen de lo que ya promete la landing
 * (`pages/gloma.tsx`: FAQ, `PRECIOS`, plan P1 «Permanencia 6» del CEO del
 * 2026-10-28). Si cambian los precios, la permanencia o la prueba gratis, se
 * cambia también aquí, o la página y los términos se contradicen. Por la misma
 * decisión que la de `/privacidad` (CEO, 2026-09-27) no nombra razón social
 * ni NIT.
 *
 * Es pública: vive en el allowlist del middleware para los dominios de la
 * marca y en `PUBLIC_PAGES` de `_app.tsx`.
 */

const BRAND = {
  bgBase: '#101817',
  mint: '#4DB6AC',
  text: '#E6EFEE',
  textMuted: 'rgba(230,239,238,0.72)',
  border: 'rgba(77,182,172,0.15)',
};

const VIGENCIA = '30 de diciembre de 2026';

const SECCIONES: { titulo: string; parrafos: string[] }[] = [
  {
    titulo: 'Qué es Gloma y cuándo aplican estos términos',
    parrafos: [
      'Gloma es una plataforma que atiende por WhatsApp a los clientes de tu empresa con un agente de inteligencia artificial, y le pasa a tu equipo las conversaciones que necesitan a una persona. Incluye la bandeja de conversaciones, las campañas de envío y los reportes.',
      'Estos términos aplican cuando creas una cuenta, empiezas la prueba gratis o contratas un plan. En ellos, «tú» o «el cliente» es la empresa que usa Gloma, y «tus clientes» son las personas que le escriben a tu empresa.',
    ],
  },
  {
    titulo: 'Prueba gratis',
    parrafos: [
      'Los primeros 14 días son gratis y no te comprometen a nada. Al terminar te mostramos el reporte de la prueba y decides si sigues. Si no sigues, no pagas nada.',
      'Durante la prueba el agente trabaja con un número limitado de productos o servicios, según lo que se indique en glomacx.com.',
    ],
  },
  {
    titulo: 'Plan, precios y cobro',
    parrafos: [
      'Si sigues después de la prueba, pagas una mensualidad. Incluye 1.000 conversaciones al mes, el soporte y el mantenimiento. La instalación no tiene costo. Los precios vigentes son los publicados en glomacx.com o los de la propuesta que aceptaste por escrito, e incluyen el IVA y la tarifa que cobra Meta por los mensajes de WhatsApp.',
      'Una conversación es un chat con uno de tus clientes dentro de una ventana de 24 horas. Si el mismo cliente vuelve a escribir después de esas 24 horas, cuenta como una conversación nueva. Las conversaciones que pasen de las incluidas en el plan y los mensajes de campañas se cobran al valor publicado.',
      'La mensualidad se cobra de forma automática, cada mes, a la tarjeta que registres. El cobro lo procesa Wompi: Gloma no ve ni guarda el número de tu tarjeta. Si un cobro no se puede hacer, lo intentamos de nuevo hasta tres veces; si ninguno pasa, el servicio puede suspenderse hasta que registres otra forma de pago.',
      'Puedes apagar el cobro automático desde la sección de tu plan en la plataforma. Apagarlo no cancela lo que falte de la permanencia.',
    ],
  },
  {
    titulo: 'Permanencia y salida anticipada',
    parrafos: [
      'El plan es de mínimo 6 meses, contados desde el primer cobro. Si decides salir antes, pagas el valor por mes que falte que indique tu plan; hoy es de 150.000 COP por cada mes que falte.',
      'Después de los 6 meses el plan sigue mes a mes y puedes salir cuando quieras, avisándonos antes de tu siguiente fecha de cobro a contacto@glomacx.com. El mes que ya empezó no se devuelve.',
    ],
  },
  {
    titulo: 'Lo que hace el agente y lo que no',
    parrafos: [
      'El agente contesta solo con la información que nos das: tarifarios, planes, políticas y disponibilidad. Tiene instrucciones para no inventar precios, cupos ni promociones, y para pasarle la conversación a tu equipo cuando le falta un dato o el cliente pide hablar con una persona.',
      'Aun así, es un sistema de inteligencia artificial y puede equivocarse. Por eso la confirmación de reservas, cupos y pagos la hace tu equipo. Tú eres responsable de que la información que nos entregas esté completa y al día, y de avisarnos cuando cambie.',
    ],
  },
  {
    titulo: 'Lo que te corresponde como cliente',
    parrafos: [
      'Usar WhatsApp conforme a las políticas de Meta: entre ellas, enviar campañas y mensajes de marketing solo a personas que aceptaron recibirlos, y respetar a quien pide no recibir más mensajes. Si Meta bloquea o limita tu número por el uso que tu empresa le da, eso no es una falla del servicio.',
      'No usar Gloma para enviar contenido ilegal, engañoso o que no tengas derecho a usar.',
      'Cuidar los accesos de tu equipo a la plataforma. Lo que se haga con una cuenta de tu empresa se entiende hecho por tu empresa.',
    ],
  },
  {
    titulo: 'Los datos de tus clientes',
    parrafos: [
      'Los datos de las personas que le escriben a tu empresa son de tu empresa. Frente a la Ley 1581 de 2012, tu empresa es la responsable de su tratamiento y Gloma actúa como encargada: los tratamos por cuenta tuya, solo para prestarte el servicio, y no los vendemos ni los usamos para enviarles publicidad de Gloma.',
      'Te corresponde contar con la autorización de tus clientes para tratar sus datos y tener tu propia política de tratamiento de datos. Cómo trata Gloma los datos, y qué proveedores intervienen, está en la política de privacidad, en glomacx.com/privacidad.',
      'Al terminar el servicio puedes pedirnos una copia de tus conversaciones o que las eliminemos.',
    ],
  },
  {
    titulo: 'Propiedad',
    parrafos: [
      'La plataforma, su código y la marca Gloma son de Gloma. Tus contenidos (tarifarios, textos, fotos, videos y conversaciones) siguen siendo tuyos; nos das permiso de usarlos solo para prestarte el servicio.',
    ],
  },
  {
    titulo: 'Disponibilidad y soporte',
    parrafos: [
      'Trabajamos para que el servicio esté disponible todo el tiempo, pero no podemos garantizarlo sin interrupciones. Gloma depende de servicios de terceros, como WhatsApp, Meta y Amazon Web Services, y cuando ellos fallan el agente puede dejar de contestar por un rato. En ese caso, las conversaciones quedan en la bandeja para que tu equipo las atienda.',
      'El soporte se presta por WhatsApp y por correo a contacto@glomacx.com.',
    ],
  },
  {
    titulo: 'Responsabilidad',
    parrafos: [
      'Gloma responde por prestar el servicio como se describe en estos términos. No responde por ventas que no se cerraron, por decisiones que tu empresa tomó con base en una respuesta del agente sin confirmarla, ni por fallas de servicios de terceros.',
      'En cualquier caso, la responsabilidad de Gloma frente a tu empresa no supera lo que hayas pagado por el servicio en los tres meses anteriores al hecho que la origina.',
    ],
  },
  {
    titulo: 'Suspensión del servicio',
    parrafos: [
      'Podemos suspender el servicio si hay pagos pendientes o si la cuenta se usa en contra de estos términos o de las políticas de WhatsApp. Antes de suspenderlo te avisamos, salvo que haya un riesgo para tus clientes, para otros clientes de Gloma o para la plataforma.',
    ],
  },
  {
    titulo: 'Cambios a estos términos',
    parrafos: [
      'Si cambiamos estos términos, publicamos la nueva versión en esta página y te avisamos por correo con al menos 15 días de anticipación. Los cambios de precio no se aplican a la permanencia que ya está corriendo.',
    ],
  },
  {
    titulo: 'Ley aplicable y contacto',
    parrafos: [
      'Estos términos se rigen por las leyes de la República de Colombia. Para cualquier pregunta, reclamo o solicitud, escríbenos a contacto@glomacx.com.',
    ],
  },
];

export default function Terminos() {
  return (
    <>
      <Head>
        <title>Términos y condiciones del servicio · Gloma</title>
        <meta name="viewport" content="width=device-width, initial-scale=1" />
      </Head>
      <style jsx global>{`
        html,
        body {
          background-color: ${BRAND.bgBase};
        }
      `}</style>
      <main
        className="min-h-screen px-6 py-12 md:py-16"
        style={{ backgroundColor: BRAND.bgBase, color: BRAND.text, fontFamily: 'Inter, system-ui, sans-serif' }}
      >
        <div className="max-w-3xl mx-auto">
          <a href="/" aria-label="Volver a Gloma" className="inline-block mb-10">
            <Image
              src="/gloma/logo_blancotrans.png"
              alt="Gloma"
              width={320}
              height={192}
              className="object-contain h-20 w-auto"
            />
          </a>
          <h1
            className="text-3xl md:text-4xl leading-tight mb-3"
            style={{ fontFamily: 'Syne, system-ui, sans-serif', fontWeight: 700 }}
          >
            Términos y condiciones del servicio
          </h1>
          <p className="text-sm mb-10" style={{ color: BRAND.textMuted }}>
            Vigentes desde el {VIGENCIA} ·{' '}
            <a href="/privacidad" className="underline">
              Política de privacidad
            </a>
          </p>
          <div className="space-y-8">
            {SECCIONES.map((s) => (
              <section key={s.titulo} className="pt-6" style={{ borderTop: `1px solid ${BRAND.border}` }}>
                <h2 className="text-lg font-semibold mb-3" style={{ color: BRAND.mint }}>
                  {s.titulo}
                </h2>
                {s.parrafos.map((p) => (
                  <p key={p} className="text-base leading-relaxed mb-3" style={{ color: BRAND.textMuted }}>
                    {p}
                  </p>
                ))}
              </section>
            ))}
          </div>
          <a
            href="/"
            className="inline-block mt-12 px-6 py-3 rounded-full text-sm font-semibold"
            style={{ backgroundColor: BRAND.mint, color: BRAND.bgBase }}
          >
            Volver a Gloma
          </a>
        </div>
      </main>
    </>
  );
}
