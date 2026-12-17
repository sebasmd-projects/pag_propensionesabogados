/*
 * El selector «Tarjetas | Tabla» del portal con varios asuntos.
 *
 * Sin este fichero el cliente ve las tarjetas, que ya traen su enlace «Ver
 * detalle»: el selector nace oculto (`hidden`) y solo se muestra aqui. La
 * eleccion se recuerda en `localStorage` si el navegador lo permite; si no,
 * (navegacion privada, almacenamiento bloqueado) la pantalla funciona igual y
 * simplemente arranca en tarjetas.
 *
 * La tabla es una DataTable que se creo con su panel oculto, asi que al
 * mostrarla hay que decirle que recalcule anchos (`columns.adjust()`) y el
 * alto que le cabe (`gestor_tables.js` lo recalcula en el evento `resize`).
 */
(() => {
  const raiz = document.querySelector('[data-case-views]');
  if (!raiz) return;

  const CLAVE = 'cp-vista-casos';
  const leer = () => {
    try { return window.localStorage.getItem(CLAVE); } catch (e) { return null; }
  };
  const guardar = valor => {
    try { window.localStorage.setItem(CLAVE, valor); } catch (e) { /* sin almacenamiento */ }
  };

  const selector = raiz.querySelector('[data-view-switcher]');
  const botones = [...raiz.querySelectorAll('[data-view-btn]')];
  const paneles = [...raiz.querySelectorAll('[data-view-panel]')];
  if (!selector || !botones.length) return;

  // La tabla se creo con su panel oculto (ancho 0): al mostrarla hay que
  // recalcular anchos y que Responsive decida de nuevo que columnas caben.
  const recalcular = () => {
    if (typeof DataTable === 'undefined' || !DataTable.tables) return;
    const api = DataTable.tables({ visible: true, api: true });
    api.columns.adjust();
    if (api.responsive && api.responsive.recalc) api.responsive.recalc();
  };
  let pendiente;
  window.addEventListener('resize', () => {
    clearTimeout(pendiente);
    pendiente = setTimeout(() => {
      if (!raiz.querySelector('[data-view-panel="table"]').hidden) recalcular();
    }, 150);
  });

  const aplicar = vista => {
    paneles.forEach(panel => { panel.hidden = panel.dataset.viewPanel !== vista; });
    botones.forEach(boton => {
      const activo = boton.dataset.viewBtn === vista;
      boton.classList.toggle('active', activo);
      boton.setAttribute('aria-pressed', activo ? 'true' : 'false');
    });
    if (vista === 'table') {
      recalcular();
    }
  };

  selector.hidden = false;
  botones.forEach(boton => {
    boton.addEventListener('click', () => {
      aplicar(boton.dataset.viewBtn);
      guardar(boton.dataset.viewBtn);
    });
  });

  aplicar(leer() === 'table' ? 'table' : 'cards');
})();
