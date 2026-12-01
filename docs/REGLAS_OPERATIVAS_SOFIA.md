# Reglas Operativas y Carriles Blindados — Sofía AI (Consultorios)

> **Principio rector:** Sofía se presenta a los consultorios como un **sistema abierto y calibrable** según la rutina de cada clínica. Estas reglas definen **qué tiene permitido hacer cada rol, qué está estrictamente prohibido y en qué orden decide el sistema** para que ningún flujo se cruce ni se rompa al sumar nuevos trámites.

---

## 1. Matriz de Roles y Permisos (Qué SÍ / Qué NO)

| Rol | Quién es | Qué SÍ puede hacer | Qué NO puede pasar jamás |
| :--- | :--- | :--- | :--- |
| **Secretaría / Dirección** | Teléfono configurado como `owner_phone` del consultorio. | • Consultar y cerrar recetas (`recetas`, `receta lista`, `recetas listas`, `receta lista #ID`).<br>• Gestionar agenda (`reporte`, `mantener a [Nombre]`, `liberar turnos`, `recordatorios ahora`).<br>• Pausar/reactivar el piloto automático (`pausar sofia`, `activar sofia`, `estado`).<br>• Responder consultas escaladas por Sofía (RAG Orgánico) para responder al paciente y memorizar la regla.<br>• Cargar turnos, lista de espera, avisos de feriados o imprevistos médicos por texto o audio. | • **Nunca** ser tratado como paciente ni caer en respuestas genéricas de recepción.<br>• Si envía un texto no reconocido, recibe el **Panel de Secretaría** con los comandos disponibles. |
| **Paciente** | Cualquier número externo al `owner_phone` (o un botón interactivo de turno). | • Confirmar, cancelar o reprogramar su turno.<br>• Aceptar o declinar un hueco ofrecido por lista de espera o adelanta-turnos.<br>• Solicitar renovación o revisión de recetas digitales (PAMI, Iosper, OSECAC, prepagas y particulares).<br>• Consultar horarios, ubicación, profesionales, obras sociales y normas cargadas del consultorio. | • **Nunca** ejecutar comandos administrativos (`pausar`, `recetas listas`, `liberar`, `reporte`).<br>• **Nunca** ver datos de otros pacientes ni etiquetas técnicas internas.<br>• **Nunca** recibir diagnósticos, cambios de dosis ni consejos clínicos de la IA. |
| **Modo Jefe / Pruebas** | Teléfono de Dirección de Agencia (`is_boss_number`). | • Administrar la agencia en Modo Jefe.<br>• Activar demos en vivo y probar flujos de paciente explícitamente con `modo paciente <consultorio>` o `#<consultorio>`, y salir con `modo jefe` / `salir`.<br>• Responder comandos de secretaría o consultas pendientes cuando su número actúa como `owner_phone` en una demo. | • No mezclar una respuesta a una consulta pendiente de secretaría con el chat de Modo Jefe.<br>• No quedar atrapado en el escudo de secretaría cuando está explícitamente en `modo paciente`. |

---

## 2. Límites Duros de Sofía (Guardrails Clínicos y Operativos)

Sofía tiene **estrictamente prohibido**:
1. **Actuar como médica:** nunca diagnostica, sugiere medicamentos, modifica dosis ni evalúa síntomas (ante urgencias o cuadros clínicos, deriva a consulta médica o guardia).
2. **Prometer lo que no depende del consultorio:** nunca confirma stock en farmacias ni asegura que una receta ya impactó en la obra social hasta que la doctora/secretaría confirme la carga.
3. **Inventar información:** si un paciente pregunta un arancel, obra social, requisito o excepción que **no está** en la base de conocimiento oficial, Sofía no adivina → consulta a secretaría (`[CONSULTAR_ADMINISTRACION]`) y aprende la respuesta oficial.
4. **Cruzar roles:** secretaría solo opera en carril administrativo; pacientes solo operan en carriles de atención.
5. **Exponer comandos internos:** ninguna etiqueta técnica (`[AGENDAR_TURNO]`, `[PEDIR_RECETA]`, `[CONSULTAR_ADMINISTRACION]`, `[CANCEL_APPOINTMENT_INTENT]`) puede salir en el mensaje al paciente.

---

## 3. Orden de Prioridad — Los 4 Carriles Blindados

Cuando entra un mensaje de WhatsApp para un consultorio, el despachador evalúa en este orden estricto:

```text
Mensaje entrante
   │
   ▼
[Carril 0 — El Portero (Rol)]
   ├─ ¿Es Secretaría/Dirección (y no está en modo simulación ni tocó botón de paciente)?
   │     └─► CARRIL SECRETARÍA (comandos, recetas, RAG pendiente, instrucciones admin, panel de ayuda).
   │         Fin: jamás baja a carriles de paciente.
   │
   └─ Es Paciente (o simulación explícita de paciente)
         │
         ▼
   [Carril 1 — Turnos y Huecos]
      • Botones interactivos (confirmar, cancelar, lista de espera 1 a 1, adelanta-turnos, imprevisto médico).
      • Respuestas de texto sobre ofertas activas, corte de las 18:00 hs (confirmación tardía) o turno próximo.
         │ (si no aplica)
         ▼
   [Carril 2 — Recetas y Farmacia + Carril 3 — Consultas/FAQ y Memoria]
      • Motor conversacional con memoria reciente de sesión (soporta pedidos en varios mensajes).
      • Captura estructurada de recetas multi-obra social (Nombre, DNI/Afiliado, Obra Social, Medicación) → alerta a Secretaría.
      • Agendamiento autónomo si el paciente solicita turno nuevo.
      • Respuestas basadas en base de conocimiento + FAQs aprendidas.
      • Salida segura (Escudo): ante duda fuera de base → consulta a Secretaría y memoriza.
```

---

## 4. Extensibilidad (Propuesta Abierta)

Cuando un consultorio requiera trámites adicionales (por ejemplo: **órdenes de estudios, certificados médicos o envío de fotos de carnet/recetas**), se agregan como un nuevo bloque dentro de los carriles de paciente y su correspondiente comando en Secretaría, **sin modificar el Portero ni los carriles ya validados**.
