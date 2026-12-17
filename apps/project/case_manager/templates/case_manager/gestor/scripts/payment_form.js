/* Gestión de Pagos se inicializa independientemente de la clasificación. */
(() => {
  const column = input => input.closest('[data-field-for]');
  const show = (box, visible) => {
    if (!box) return;
    box.hidden = !visible;
    box.classList.toggle('d-none', !visible);
  };
  const outcome = document.querySelector('select[name="outcome"]');
  const lostNote = document.querySelector('[data-outcome-lost-note]');
  document.querySelectorAll('select[name$="-mandate"]').forEach(mandate => {
    const prefix = mandate.name.slice(0, -'mandate'.length);
    const moneyField = name => document.getElementsByName(prefix + name)[0];
    const percentage = moneyField('contingency_percentage');
    const value = moneyField('contingency_value');
    const summary = mandate.closest('.card-body').querySelector('[data-finance-summary]');
    const history = mandate.closest('.card-body').querySelector('[data-payment-history]');
    const rows = history.querySelector('[data-payment-rows]');
    const historyField = moneyField('payment_history');
    const serialize = () => {
      let number = 0;
      const payments = Array.from(rows.querySelectorAll('[data-payment-row]')).map(row => {
        const kind = row.querySelector('[data-payment-kind]')?.value || row.dataset.kind;
        row.dataset.kind = kind;
        const expected = kind === 'expected';
        row.querySelector('[data-amount-label]').textContent = expected ? 'Valor esperado' : 'Valor del pago';
        row.querySelector('[data-date-label]').textContent = expected ? '(Opcional) Fecha esperada de recepción' : 'Fecha de pago';
        row.querySelector('[data-payment-next-date]').closest('.col-12').hidden = expected;
        if (expected) {
          row.querySelector('[data-payment-title]').textContent = 'Próximo a pago';
          if (row.querySelector('[data-payment-next-date]').value) row.querySelector('[data-payment-next-date]').value = '';
        }
        if (kind === 'payment') {
          number += 1;
          row.querySelector('[data-payment-title]').textContent = number === 1 ? 'Pago 1 / primer abono' : `Pago ${number}`;
        }
        const amount = Number(row.querySelector('[data-payment-amount]').value || 0);
        const date = row.querySelector('[data-payment-date]');
        // Ningun campo del pago es obligatorio: se registra el importe cuando
        // se sabe y la fecha cuando llega el comprobante.
        date.required = false;
        // Asignar `min` en cada pulsación reinicia la edición del campo de fecha
        // y corta el año a medio teclear: solo se escribe si cambia.
        const nextDate = row.querySelector('[data-payment-next-date]');
        if (nextDate.min !== date.value) nextDate.min = date.value;
        return {kind, amount, date: date.value,
          next_date: row.querySelector('[data-payment-next-date]').value,
          legacy: row.dataset.legacy === 'true'};
      });
      historyField.value = JSON.stringify(payments);
      return payments.reduce((sum, payment) => sum + (payment.kind === 'expected' ? 0 : payment.amount), 0);
    };
    const currency = n => new Intl.NumberFormat('es-CO', {style: 'currency', currency: 'COP', maximumFractionDigits: 0}).format(n);
    const updateFinance = (changed = false) => {
      const litis = mandate.value === 'Cuota litis';
      const payment = mandate.value === 'Modalidad de pago';
      const free = ['Ad honorem', 'Curaduría'].includes(mandate.value);
      const won = !!outcome && outcome.value === 'WON';
      const lost = !!outcome && outcome.value === 'LOST';
      // Con el asunto ganado la cuota litis con porcentaje es un valor por
      // cobrar y admite abonos; no ganado la deja en 0 sin borrar el valor.
      const fixed = litis && (percentage.value === '0' || won);
      const noPercentageRule = litis && percentage.value !== '0';
      if (lostNote) show(lostNote, lost && noPercentageRule);
      const visibility = {contingency_percentage: litis, contingency_value: litis,
        agreed_fee: payment, paid_amount: fixed};
      Object.entries(visibility).forEach(([name, visible]) => {
        const input = moneyField(name);
        // Al cambiar modalidad se eliminan importes que ya no aplican.
        if (free || (changed && !visible && !(payment && name === 'paid_amount'))) input.value = '0';
        input.disabled = free;
        show(column(input), !free && (visible || (!changed && input.classList.contains('is-invalid'))));
      });
      document.querySelector(`label[for="${value.id}"]`).textContent = fixed ? (won && percentage.value !== '0' ? 'Valor ganado (por cobrar)' : 'Valor fijo cerrado') : 'Valor esperado / expectativa';
      value.disabled = free || (litis && percentage.value === '');
      show(column(moneyField('show_in_dashboard')), !free);
      show(mandate.closest('.card').querySelector('[data-contingency-help]'), litis);
      show(history, payment);
      history.querySelectorAll('input, select, button').forEach(input => { input.disabled = !payment; });
      if (payment) moneyField('paid_amount').value = serialize();
      const agreed = Number(moneyField(payment ? 'agreed_fee' : 'contingency_value').value || 0);
      const paid = Number(moneyField('paid_amount').value || 0);
      show(summary, payment || litis || free);
      summary.textContent = free
        ? `${mandate.value}: servicio gratuito. Sin honorarios, pagos ni saldo por cobrar.`
        : payment || fixed
        ? `Total del contrato: ${currency(agreed)} · Total pagado: ${currency(paid)} · Saldo pendiente: ${currency(Math.max(0, agreed - paid))}`
        : lost && litis
        ? `No ganado: la expectativa de ${currency(agreed)} cuenta como $ 0 (el valor se conserva).`
        : `Expectativa: ${currency(agreed)}`;
    };
    mandate.addEventListener('change', () => updateFinance(true));
    if (outcome) outcome.addEventListener('change', () => updateFinance());
    percentage.addEventListener('change', () => updateFinance(true));
    ['contingency_value', 'agreed_fee', 'paid_amount'].forEach(name => moneyField(name).addEventListener('input', () => updateFinance()));
    const addRow = kind => {
      if (rows.children.length >= 100) return;
      const row = history.querySelector('template').content.firstElementChild.cloneNode(true);
      row.dataset.kind = kind;
      row.querySelector('[data-payment-kind]').value = kind;
      rows.append(row);
      updateFinance();
      row.querySelector('input').focus();
    };
    history.querySelector('[data-add-payment]').addEventListener('click', () => addRow('payment'));
    history.querySelector('[data-add-expected]').addEventListener('click', () => addRow('expected'));
    // Las fechas no se procesan mientras se teclean: se validan al confirmarse
    // el valor (change) o al enviar, cuando el año ya está completo.
    rows.addEventListener('input', event => { if (event.target.type !== 'date') updateFinance(); });
    rows.addEventListener('change', () => updateFinance());
    rows.addEventListener('click', event => {
      const button = event.target.closest('[data-remove-payment]');
      if (!button) return;
      const row = button.closest('[data-payment-row]');
      if (row.dataset.kind !== 'administrative') row.remove();
      updateFinance();
    });
    mandate.form.addEventListener('submit', () => { if (mandate.value === 'Modalidad de pago') serialize(); });
    updateFinance();
  });
})();
