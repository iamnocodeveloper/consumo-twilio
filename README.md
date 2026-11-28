# Consumo Twilio por grupos

Panel mínimo con dos vistas: **Cliente 2** y **Capi**.

- Costo real por subcuenta: `Usage/Records/Monthly` de Twilio (dato de factura).
- Reparto por número: proporcional a los mensajes enviados en el mes.
- Saldo: se registra a mano lo recargado (real) y se muestra x2 (margen 50%).
  El consumo se descuenta también x2, así el margen queda exacto.
- Variables: `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `PANEL_ADMIN_PASS`,
  `PANEL_CLIENTE_PASS`, `PANEL_SECRET`, `MARGEN` (2 por defecto).
- Volumen `/data` para `recargas.json`.
