# Diseño del agente QA de RTPE

Fecha: 2026-11-18. Alcance inicial: realms qa1 y qa2 (cloud: proscloud y congacloud). Preview y prod se habilitan después.

## Principio
El agente es una capa de orquestación y análisis en Python. Los ejecutores (k6, Playwright) y los pipelines ya existen y se reutilizan. El agente elige, parametriza, ejecuta, compara y reporta.

## Capas
- L0 Clientes: clientes Python (httpx) generados desde los OpenAPI de los 6 servicios (conversion, dimension, lookup, evaluation, prontoui, uom). Auth JWT-bearer firmado con llave privada PEM por service account.
- L1 Componentes: una acción de negocio cada uno, con manifiesto YAML (requires, produces, destructive, prod_safe, cleanup). Ver `components/`.
- L2 Fixtures: datasets del catálogo (`catalog/datasets.yaml`), tomados de Confluence 380778856.
- L3 Recetas: smoke, funcional, e2e, carga, soak, spike, seguridad, UI. Cada receta declara dataset, servicios y umbrales.
- L4 Agente: intención -> plan -> ejecución -> análisis -> reporte.

## Ejecutores existentes (ver `catalog/executors.yaml`)
- k6 moderno: tools/testing/RTPEPerformanceTestSuite/k6 (DRY_RUN=true por defecto, redacción de secretos, smoke/high/heavy, health check read-only).
- k6 anterior: tools/k6 (RTPE, RTPE-E2E, UOM-E2E y escenarios por servicio). Se ejecuta con `rtpe-qa k6-legacy`; clasificación y bloqueos en `catalog/legacy-k6.yaml`.
- Playwright API: tools/playwright/RTPE-API-Test-Suite (lista permitida de realms por nivel safe/preview/prod).
- Pipelines ADO: pronto-azure-devops/azure-devops/pipelines/load-testing/qa2usc.

## Observabilidad
- Prometheus: k6 ya escribe con remote write (p75, p90, p95, p99, avg, min, max). Es la fuente de baselines por build.
- Loki: logs de errores por ventana de tiempo o correlation-id.
- Grafana: dashboards y contexto.

## Seguridad (reglas del agente)
1. DRY_RUN=true por defecto. Siempre ensayar primero y mostrar tenant, realm y service account resueltos.
2. Realms solo desde `catalog/realms.yaml`. Alcance actual: solo qa1 y qa2. Preview y prod están fuera de alcance para todo acceso, la observabilidad incluida, hasta que el usuario diga lo contrario (decisión del usuario, 2026-12-02); `ALLOW_PREVIEW=true` y `ALLOW_PROD=true` siguen en el código como bloqueo, pero no se usan.
3. Credenciales solo desde variable secreta o secure file de ADO, o un PEM local ignorado por git. Nunca en el repo, chat ni logs.
4. Los datasets catalogados son de SOLO LECTURA: se leen y se evalúan (smoke, carga, performance), pero nunca se borran, truncan, renombran ni modifican, ni tampoco lo que tienen dentro, porque los usan pruebas automatizadas. El agente solo escribe o borra lo que creó en el run actual (nombres con el tag `QA<yyyymmddHHMM><4>`), solo en realms safe y siempre limpia al final. Nunca borrados masivos. Lo aplica el código (`rtpe_qa.protected.DataGuard`).
5. Los OpenAPI son una guía. `catalog/verified-behavior.yaml` prevalece cuando difiere.

## Capacidad por realm
`catalog/capacity.yaml` guarda, para qa2 (staging), qa1 (qa1s1), us0s1, eu0s1, us1s1 y eu1s1: réplicas, CPU y memoria por pod (request/limit), uso de CPU y memoria, rps (promedio, p95, máximo), p99, 5xx y reinicios de los últimos 30 días, y los nodos que alojan RTPE. Fuente: Prometheus de cada realm (2026-11-19).
Presupuesto de carga por servicio: capacidad = réplicas x CPU por pod; se usa hasta el 70 %; se resta el p95 del mes; se divide por el costo observado por request; techo = mínimo entre eso y 2 veces el pico observado. Las pruebas de carga empiezan en el p95 y suben x1.5 por etapa hasta el techo o hasta que falle un gate. Solo en qa1 y qa2; en preview y prod el presupuesto es informativo. `rtpe-qa capacity --realm <realm>` lo muestra.

## Casos de uso
- Degradación: métrica sospechosa en Prometheus -> comparar con baseline por build -> aislar por componente (health check, lookup, conversión directa vs bridge, evaluation con 1 a 10 lookups, cache eviction, BFF vs servicio directo) -> reporte con componente y factor de escala.
- Ticket B2BL3: leer ticket (Jira) -> ventana de tiempo en Loki -> reproducir con cliente Python -> reducir payload al mínimo que falla -> correr dependencias por separado -> comparar contra tenant bueno -> publicar diagnóstico en el ticket -> guardar como regresión.

## Pipeline ADO unificado
Una plantilla parametrizada (CLOUD, REALM, NAMESPACE, SERVICE_ACCOUNT_ID, SUITE, DATASET, tasas por servicio) reemplaza los pares `*-conga.yaml`.
Etapas: Preflight (DNS, TCP, TLS, RTT, carga de control) -> Datos aislados -> Ejecución -> Recolección -> Análisis (percentiles vs Prometheus, varias corridas) -> Publicación (Teams, ticket) -> Limpieza (siempre).
Si la variación de la carga de control es alta, la corrida se marca inconclusa y se repite.

## Plan
1. Repositorio, CLAUDE.md, catálogos y manifiestos (este paso).
2. Clientes Python y auth JWT, guards de realm y DRY_RUN, health check en qa1 y qa2.
3. Wrapper para lanzar k6 y Playwright y leer resultados de Prometheus.
4. Skills de triage de tickets y análisis de degradación.
5. Plantilla ADO unificada con preflight.

## Pendientes
Estado al 2026-12-02 (lo que sigue abierto; el detalle está en las secciones de abajo, en los catálogos y en
`docs/work-log-2026-11-28.md`, `docs/work-log-2026-11-30.md`, `docs/work-log-2026-12-01.md` y
`docs/work-log-2026-12-02.md`, los registros del trabajo de herramientas y cobertura):
- Validación de qa2usc con las cuentas EC (pedido del usuario del 2026-12-02): hechos smoke, funcional, e2e, contrato,
  S1-S11, las sondas de seguridad por operación (1824, 0 fallos) y las cargas cortas (13 corridas, 53 min, rtpe-ec con
  sus datos propios: 0 % de respuestas inesperadas, sin 5xx, todo coincide del lado del servidor), con 0 restos. Quedan
  23 lecturas que no tenían veredicto de carga ni de performance en qa2usc (2026-12-02/03, partes F y G: `ec_own` cubrió 18 y se midieron en vivo, 5 corridas sin 5xx y 0 restos). CERRADO el 2026-12-03: las 5 rutas de unidades de conversion se midieron con company-p (aprobación `three-accounts-qa1-qa2-standing`; sanity QA202612032128F46A, carga corta QA202612032129HJWN: 5 pass de carga y 5 de performance, servidor coincide, 0 restos) y las 6 `searchAdvanced` también (6 pass, QA202612032026WWDW). Ya no queda ninguna de las 23 sin veredicto (`docs/work-log-2026-12-02.md`, sección 6; antes: divisas sin
  par propio en el fixture, nombres de funciones y operadores, uom por id sin categoría posible en RTPE-EC, unidades de
  conversion, rutas de escala). Las rutas de unidades de conversion siguen verificadas en qa2usc solo con company-p
  (nominal): las tres cuentas EC responden 403 (hueco de cuenta). Dónde caen las sondas de uom y pronto-ui no se puede
  medir desde aquí (sin contadores de peticiones).
- Suite de UI (Pronto UI) EN PAUSA por decisión del usuario del 2026-12-03 ("no sigamos con las pruebas de pronto ui hasta nuevo aviso"):
  no correr `rtpe-qa ui run` ni `ui login` hasta que el usuario lo pida. Motivo: el 2026-12-03 el WAF de PROS bloqueó el Edge
  automatizado ("Request Rejected", trace BOT 4331625962873019573); el login interactivo ahora usa Edge normal por el puerto
  de depuración (`ui.py`) y la sesión quedó guardada en `.tmp/ui-auth/`. Abierto: permiso del WAF (soporte de PROS).
  Antes: falta el inicio de sesión del usuario (`uv run rtpe-qa ui login --realm qa2`, una vez, en el Edge que abre
  el agente); después `rtpe-qa ui run --realm qa2 --live`. Dos esperas de 15 min sin inicio de sesión.
- Clúster que sirve las peticiones (`rtpe-qa route-check`, `catalog/serving.yaml`): el enrutamiento sigue al tenant
  (`serving-cluster-depends-on-tenant`, confirmado el 2026-12-02). Desde la red del agente las cuatro entradas (qa1 y
  qa2, hosts POD y PODPPS) llevan a Control Developers a qa1s1, y el tenant RTPE-EC (rtpe-ec, rtpe-ec2 y rtpe-ec3, tres
  entornos) llega a qa2usc por los hosts POD y PODPPS de qa2. Por eso qa2usc se valida desde esta red con las cuentas
  EC (sus presupuestos de carga en qa2 son los de qa2usc); el pipeline de ADO queda para los tenants que aquí llegan a
  qa1s1 y para la red propia de los agentes, y lo registra y lo ejecuta el usuario (`pipelines/README.md`; no se
  ejecutó nunca en esos pools). Cada medición vale solo para su tenant (y, si sus entornos llegaran a diferir, solo para
  el entorno medido); los demás usan el clúster propio del realm y el presupuesto más estricto. Falta: el porqué
  (equipo de plataforma) y los tenants sin medir (company-p, global-platform-qe y smoke-test necesitan aprobación del
  usuario; sus corridas quedan nominales); uom y pronto-ui de RTPE-EC: qa2usc podpps (medido por bytes el 2026-12-02,
  QA202612021300L914). Carga en qa1: permitida
  (decisión del usuario del 2026-12-01). Solo se leen los Prometheus de qa1s1 y qa2usc (regla 2 de CLAUDE.md).
- Prometheus: desde esta red los dos (qa1s1 y el proxy de Grafana) respondieron 403 el 2026-12-02 de 02:06 a 02:22 UTC;
  la comprobación de ruta y la comparación del servidor lo necesitan. Los tres informes locales que se perdieron en ese
  rato se recuperaron (mismos resultados).
- Comparación del lado del servidor: resuelta el 2026-12-01 (`rtpe-qa compare --run <testid>`); uom y pronto-ui no
  exponen métricas de peticiones (solo CPU). Loki sigue pidiendo inicio de sesión (no se volvió a probar).
- Carga y performance de lecturas: verificadas 193 operaciones de carga y 195 de performance (matriz, de 209 y 195 planificadas) (cargas cortas del 2026-11-30 por los hosts de qa2,
  del 2026-12-01 y 2026-12-02 por los de qa1, y una con RTPE-EC por qa2 en qa2usc). Sin verificar: soak/spike/stress
  (carga larga o alta: necesita un pedido explícito del usuario). Sin veredicto de performance en qa1 quedan 2 de los
  71: lookup `GET /table` (500 conocido en Control Developers; tiene veredicto con RTPE-EC en qa2usc) y prontoui
  `getLookups` (el mismo 500; `reads-prontoui-ec-lists` lo mide con una cuenta EC, no autorizada en esta pasada). En
  observación: `prontoui-transport-eof-burst` (no se repitió en la nueva comprobación) y `uom-search-product-500` (200 el
  2026-12-02). 16 escrituras que solo cubren los escenarios heavy y high de la suite k6 (EC, carga alta).
- Herramientas: los 456 endpoints elegibles tienen herramienta propia desde el 2026-12-01 y 454 se verificaron en vivo
  con ella. Faltan dos: prontoui `searchSimpleQueryString` (`bff_search_nodes` necesita una jerarquía indexada con
  `index_dimension`, solo cuentas EC; la receta dimension-index sí la verificó) y uom `BatchDeleteUom` (500 conocido,
  `uom-batch-delete-500`; la herramienta lo informa).
- Smoke (2026-12-04): `rtpe-qa sweep --smoke` (19 lecturas de `smoke_reads` en `catalog/sweep.yaml`) pasó 19 de 19 en qa2 y qa1 (QA2026120422277ILZ, QA2026120422278DW3); smoke planificado 195 de 456 (43%), verificado en vivo. Actualizado 2026-12-09: `retrieveExactRecord_1/_2` y 12 POST/negativas (`smoke_extra`: `searchAdvanced*`, credential, scale, debug) se sumaron: 33 de 33 en qa1 y qa2; smoke 208 de 456 (46%). Los `getUserData` (prontoui, uom) se cubren con la receta `lifecycle-user-data` (tipo smoke, crear -> leer -> borrar, 0 restos en qa1 y qa2): smoke 214 de 456 (`docs/work-log-2026-12-04.md`, `docs/work-log-2026-12-09.md`).
- Instalación personal de la skill: la ejecuta el usuario (`uv run rtpe-qa skill install --personal --yes`).
- Hallazgos abiertos para los equipos de producto (ids de error en `catalog/verified-behavior.yaml`, todas las entradas
  con `status: open`): `conversion-delete-currency-500`, `conversion-currency-code-undeletable`, `uom-batch-delete-500`,
  `uom-create-category-500-companyp`, `lookup-list-500-control-developers`, `dimension-label-delete-stale-reads` (nuevo
  el 2026-11-30, dos tenants), `dimension-delete-label-500` (reclasificado: etiqueta en un locale no declarado
  descartada con 204, y DELETE de una etiqueta inexistente con 500), `dimension-hierarchy-outlives-dimension`,
  `evaluation-deleted-method-reappears` (reproducido en dos tenants el 2026-11-30), `evaluation-supporting-info-500-rtpe-ec-3`
  (nuevo el 2026-12-02, solo ese entorno), `prontoui-lookup-list-items-without-structure` (contrato, nuevo el
  2026-12-02: el BFF de lookup responde algunas tablas sin accessSequence ni columns) y, menor,
  `prontoui-resources-empty-key`. En observación: `lookup-deleted-table-read-lag`, `prontoui-transport-eof-burst` y
  `uom-search-product-500`.
- Objetos que quedan para siempre (sin ruta de borrado o con su única limpieza usada): divisas QA202611272317CRRZ_C y
  QA202611281624WB5D_C1 (Control Developers) y el código de divisa QA202611281620SMV8_K (RTPE-EC). Aceptados por la
  decisión del usuario del 2026-11-30 (repetida el 2026-12-01): QA202611301609Z4ZJ_K y QA202612011559DS5K_K (RTPE-EC),
  un código por cada ejecución de `lifecycle-conversion-currency-codes` o sesión con `upsert_currency_code`
  (`permanent` en `catalog/leftovers.yaml`).
- Envoltorios MCP (2026-12-02, `rtpe_qa.mcp_commands`): run_sweep, run_security, run_load (solo sanity, short y baseline),
  run_compare, run_route_check, run_quiet_check, run_leftovers y run_verified; cada uno ejecuta la CLI real en un proceso
  hijo, con los mismos guards (dry run por defecto, aprobaciones, longrun, ventanas, solo los dos Prometheus). Soak, spike
  y stress siguen solo por CLI y con pedido explícito. Las herramientas de
  unidades del servicio conversion ya existen y se validaron en vivo una vez con company-p (aprobación de un solo uso,
  consumida): otro uso de company-p necesita una aprobación nueva.
- Smoke sin verificar: `lookup.getTableMetadataByName` (el smoke de k6 solo la lee antes de crear la tabla: 404).
- Suites externas: la lista de realms de Playwright (env.ts) no tiene `qa1` (tiene `qa1s1`) y trata `qa2` como realm
  propio (`todo` en `catalog/realms.yaml`); se cambia allí, con revisión (el agente no escribe fuera del repo).

## Toolkit de escenarios (2026-11-19)

Todo pasa por el cliente genérico (`generic.py`), así que cada escenario hereda los mismos guards: dry run por
defecto, realm/tier/cuenta, run tag en lo que se escribe, datasets de solo lectura y nada masivo.

| Escenario | Comando | Qué hace | Escribe |
|---|---|---|---|
| Health | `health` | 22 GETs de los 6 servicios | no |
| Contrato / regresión de lectura | `sweep` | todos los GETs que se pueden parametrizar con el dataset (140 con dataset1), valida contra el spec y clasifica pass / contract / drift / server / known | no |
| Funcional | `recipe run dataset1-functional`, `negative-reads` | valores esperados de Dataset1 (PMn = 7 x n), 404 de objetos inexistentes | no |
| E2E | `recipe run e2e-mini` | datos propios con run tag en los 4 servicios, evalúa, lee y borra todo (cleanup siempre, en orden inverso) | sí, solo lo suyo |
| Seguridad | `security` | S1-S11: sin token, token inválido, `alg=none`, token de otro servicio, aislamiento entre tenants, headers, trazas en errores, entradas hostiles en GETs, http plano, CORS, TRACE | no |
| Carga | `load --profile sanity/load/stepped/spike/soak/breakpoint/b2bl3-10596` | k6 `ramping-arrival-rate` con workloads de lectura; techo de `capacity.yaml`; soak en segmentos de 50 min (vida del token: 60 min) | no |
| Suites existentes | `k6-suite <scenario>`, `playwright <group>` | ejecuta la suite k6 o Playwright con el target del agente; credenciales solo por entorno | según la suite |
| Degradación | `compare --baseline 26h..24h --current 2h` | Prometheus: p99, rps, 5xx, CPU, throttling, restarts por servicio; gates; ordena por el servicio que más cambió | no |
| Ruido | `preflight` | sondas de red y workload de control; CoV alto = INCONCLUSIVE | no |
| Exploración | `ops`, `call`, `example` | cualquiera de las 519 operaciones; esqueleto del body desde el spec | según la operación |
| Cobertura | `coverage [--scan ...]` | operaciones cubiertas por el agente, el sweep y las suites externas | no |

Reportes en `runs/<testid>/` (JSON + Markdown, redactados, git-ignored). Pipeline único: `pipelines/rtpe-qa-agent.yml`
(preflight -> run -> publicar `runs/`), `LIVE=false` por defecto.

Límites conocidos: las consultas PromQL de `catalog/observability.yaml` hay que confirmarlas en cada realm la
primera vez (nombres de namespace y de métricas); Playwright solo acepta STAGING_EC / QA1_EC / smoke (env.ts);
la carga con escrituras se hace con la suite k6 y una cuenta EC, no con `load`.

## Matriz endpoint x tipo de prueba y planificador (2026-11-27)

- `rtpe-qa test --service <svc> [--operation <id> | --path "<METHOD /ruta>"] --type <tipo> --realm <realm>` elige el
  mejor ejecutor EXISTENTE (regla 6) para esa operación (o para todo el servicio: el conjunto de ejecutores que lo
  cubre), resuelve realm, cloud, tenant, environment, service account y dataset con los catálogos y muestra el comando
  exacto. Solo envía con `--live`. Si nada lo cubre lo dice y sugiere lo más cercano (`call`, `example`; UI: no hay suite).
  Prioridad: comandos y recetas del agente, carga del agente, suite k6, k6 legado, Playwright; escrituras masivas bajo
  carga van a una cuenta EC (regla 7).
- Tipos (`catalog/test-types.yaml`): smoke, functional, contract, e2e, load, soak/spike/stress, performance, security, ui.
- Matriz generada desde código (`rtpe-qa matrix --write` -> `docs/test-matrix.md` y `.json`): 519 operaciones x tipo ->
  ejecutores que las envían. Un test verifica que el documento publicado coincide con el generador.
- Las suites externas se leen por análisis estático (`rtpe_qa.jsscan`, nada se ejecuta): `rtpe-qa inventory --refresh`
  escribe `catalog/suite-routes.yaml` (operaciones, variables de entorno, hosts y archivos que usa cada script).
- k6 legado (`tools/k6`) como ejecutor: `rtpe-qa k6-legacy <script|flujo>`, clasificado en `catalog/legacy-k6.yaml`
  (tipo, suite, dataset, CODE, credencial, limpieza). CODE = run tag, la limpieza de cada creador corre siempre al final,
  los borrados solo con el run tag de esos datos, bulk nunca, credenciales solo por entorno. Los scripts que no pueden
  cumplirlo (tokens en archivos, hosts fijos de otro realm, nombres sin CODE, imports rotos) quedan bloqueados.
- La suite k6 y Playwright siguen las mismas reglas: RESOURCE_PREFIX / CODE = run tag, secuencias con limpieza.
- Componentes L1 (`components/*.yaml`, 45): una acción de negocio cada uno, con operaciones y ejecutores existentes;
  `rtpe-qa components --validate` comprueba cada referencia.

## Cierre de huecos por endpoint (2026-11-27)

- Exclusiones por regla (`rtpe_qa.policy`): borrados bulk o de todo el tenant (forbidden), escrituras de configuración
  del tenant (`tenant_wide_paths`) o que no se pueden atar a objetos con el run tag (tenant-wide) y rutas que el
  servicio no sirve (`not_served` en `catalog/verified-behavior.yaml`, que manda sobre los specs). El agente nunca las
  envía, ni como sonda de seguridad; la matriz las lista aparte y cuenta la cobertura sobre las operaciones elegibles.
- Recetas de ciclo de vida generadas: `catalog/lifecycles.yaml` (fixtures: dimensión, tabla lookup, divisa propias;
  familias: crear, leer, actualizar, leer, borrar, una variante por cada forma de direccionamiento del spec) ->
  `rtpe-qa recipe generate` -> `recipes/lifecycle-*.yaml` (no se editan a mano; un test verifica que coinciden). Siguen
  tras un paso fallido (los del fixture son críticos), validan las respuestas 2xx contra el spec (avisos de contrato) y
  limpian siempre en orden inverso. Indexado, versiones y `/configure` solo en las de suite heavy (cuenta EC).
- Cliente genérico: cuerpos con el media type del spec (JSON, JSON de fabricante, text/plain, formulario); renombrar o
  actualizar un objeto exige el run tag en el nombre nuevo; un id sin JSON (versiones) se captura como texto.
- Seguridad por operación: `rtpe-qa security --operations` envía S1-S4 (sin token, token malformado, JWT sin firma,
  token de otro servicio) a cada operación elegible, escrituras incluidas, con todos los nombres, ids y textos del
  cuerpo con el run tag: un fallo de autenticación solo podría tocar datos de la ejecución.
- Regla 7: el usuario decidió (2026-11-27) mantener k6 high-create/high-delete en la cuenta por defecto
  (`rule7_exception` en `catalog/executors.yaml`); el planificador no lo penaliza ni se vuelve a plantear.
- Los payloads salen de los ejemplos del spec y de las suites existentes; aún no se verificaron en vivo. Las diferencias
  de la primera ejecución real van a `catalog/verified-behavior.yaml`.

## Validación en vivo en qa2 (2026-11-27)

- Decisiones del usuario (2026-11-27): el agente solo borra, actualiza o renombra lo que creó en la misma ejecución
  (los objetos de ejecuciones anteriores son datos existentes: `rtpe-qa leftovers` los reporta y solo se borran con la
  aprobación del usuario para esa limpieza concreta); solo escribe dentro de la carpeta del agente; las operaciones
  disruptivas sobre objetos propios (indexado, versiones, credenciales y preprocesadores propios) solo en los ciclos
  heavy, con cuenta EC, en qa2.
- Ejecutado en staging (qa2) con control-developers: preflight, health (20/22 + 2 KNOWN), sweep, eval-smoke (5/5),
  security S1-S11 (0 fallos), sondas por operación (0 accesos sin token válido; evaluation /ping es pública por
  diseño), dataset1-functional, negative-reads y e2e-mini. Tras cada escritura, `leftovers` de solo lectura.
- Lo aprendido va a `catalog/verified-behavior.yaml` en forma legible por el código: `not_served` (GET /user en
  dimension y lookup), `contract` (locales como texto, datasets sin mapear, formas de listas, configVersion; el sweep
  las da por buenas citando la entrada), `media` (los valores de atributos de dimensión van como JSON, no text/plain),
  `public` (ping) y `expect` en `catalog/sweep.yaml` (404 con id de error cuando el tenant no tiene esa configuración).
- Las sondas por operación mandan valores bien formados: los servicios resuelven la ruta antes de comprobar el token,
  así que un id que no es UUID daba 404 sin llegar a la autenticación. Los ids de las sondas son un UUID versión 5
  derivado del run tag (nunca coincide con ids que emiten los servicios) y el guard solo lo acepta en sondas.
- Verificado en vivo: `rtpe-qa verified --record` guarda el último resultado en vivo por operación y ejecutor en
  `catalog/verified-live.yaml`; la matriz muestra cobertura planificada frente a verificada.
- Hallazgo abierto: DELETE /currency/id/{id} de una divisa propia devolvió 500 dos veces (ids de error
  edcc1bc3c4aa630f y 8fa1560893460a0a, unos 5,3 s cada vez) y la divisa sigue existiendo
  (`conversion-delete-currency-500`). La limpieza aprobada por el usuario (`rtpe-qa approved-cleanup`, registrada en
  `catalog/approved-cleanups.yaml`: GET, un único DELETE sin reintento, GET) tampoco la borró. Decisión del usuario
  (2026-11-27): no crear más divisas. e2e-mini y lifecycle-conversion-currencies quedan bloqueadas (`blocked`: cuentan
  en la matriz, el planificador no las ofrece y nunca se envían en vivo) y el fixture de lookup usa CURR1 de dataset1
  solo como valor (el guard sigue rechazando cualquier escritura o borrado sobre CURR1).
- Ciclos de vida en vivo (2026-11-28): lo que fallaba por nuestra petición se corrigió en el modelo y se repitió
  (reintento al renombrar de vuelta, creación de nodos con el nivel en la URI, operaciones de registro individual de
  lookup como comprobaciones negativas, sintaxis exact por nombres, batch con error por elemento). Lo que falla por el
  servicio queda como hallazgo (`dimension-delete-label-500`, `uom-batch-delete-500`, `uom-search-product-500`).
  Una limpieza sin respuesta HTTP se reenvía una vez por una conexión nueva en la misma ejecución.

## CompanyP y huecos de cuenta (2026-11-28)

- Decisión del usuario (2026-11-27): company-p (tenant CompanyP, cuenta RTPE-Performance-Testing) sirve para las
  pruebas de companyp-default y, elegida con `--service-account company-p`, para los ciclos de vida con run tag; nunca
  para los heavy (siguen en el pool EC de qa2). control-developers sigue siendo la cuenta por defecto. En qa1 no hay
  llamadas en vivo todavía, ni siquiera de token: solo catálogo y dry runs.
- `by_realm` en `catalog/service-accounts.yaml` guarda los ids que cambian por realm. El entorno de CompanyP en qa2
  (bdd00000-0000-0000-0000-bdd000000000) se leyó con `rtpe-qa whoami` (uom GET /api/user-details: los tokens son JWE
  y no se pueden leer en el cliente); el de qa1 queda como TODO. La matriz lista las cuentas, sus huecos y las
  ejecuciones por cuenta.
- Pruebas de solo lectura en CompanyP: valores del sweep para companyp-default (nombres reales del tenant: Product,
  Customer, Plant, Sales_Person, Store; protegidos en `datasets.yaml`) y `recipes/companyp-smoke.yaml` (un lote de un
  elemento por cada método EvaluationService-*Traffic; el sweep nunca los evalúa).
- Recetas con datasets alternativos (`datasets`): el fixture de lookup usa la divisa del dataset de la cuenta elegida
  (CURR1 de dataset1 o USD en CompanyP), solo como valor.
- Huecos de cuenta (permisos de una cuenta, no hallazgos de producto): `account_gap` en `catalog/lifecycles.yaml`
  (conversion-units: control-developers y rtpe-ec reciben 403 CONV-000403 al escribir categorías de unidad; se
  planifica y ejecuta con company-p) y `denied_services` por realm en `catalog/service-accounts.yaml` (company-p no
  tiene acceso a la aplicación rtpe en qa2: no se pide el token, health, sweep y leftovers saltan prontoui y las
  recetas que lo llaman se rechazan para esa cuenta).

## Carga, rendimiento y soak/spike/stress de todos los endpoints de lectura (2026-11-28)

- Elegido por el usuario: carga, rendimiento y soak/spike para todos los endpoints de lectura (GET y los POST de solo
  lectura de `catalog/generic-client.yaml`), dentro del presupuesto de `catalog/capacity.yaml`: empezar en la tasa p95 y
  subir x1,5 por escalón hasta el techo o hasta la primera puerta que falle. Primero dry run. Las escrituras bajo carga
  siguen en la suite k6 con una cuenta EC (regla 7).
- Decisión del usuario (2026-11-28): no hay pruebas largas; cancelado del todo, no en pausa. El plan de carga de qa2 del
  2026-11-28 y su aprobación están cancelados y anulados (no se llegó a enviar nada): no se reanudan ni se reutilizan,
  aunque un mensaje posterior diga "continúa". Una prueba larga necesita una petición nueva y expresa del usuario, un
  plan nuevo y una aprobación nueva. La planificación en dry run sigue disponible.
- El código lo impone (`rtpe_qa.longrun`): una ejecución en vivo de tipo carga planificada para más de 10 min se rechaza
  antes de enviar nada (ni token, ni fixture, ni proceso) salvo con `--allow-long`, que el agente solo pasa cuando el
  usuario pide expresamente una prueba larga en esa misma petición. Cubre `load` (baseline 11 min, load, stepped,
  breakpoint, soak, b2bl3-10596), `test` y el planificador (muestran la duración y marcan los pasos largos), y los
  escenarios de carga de la suite k6 y de los scripts k6 heredados: su duración la fija el script externo, es
  desconocida y cuenta como larga. El pipeline de ADO tiene `ALLOW_LONG` (false por defecto). No afecta a los dry runs
  ni a las ejecuciones cortas: sanity (30 s), spike (unos 6 min), smoke, funcional.
- `catalog/load-reads.yaml` es el modelo; `rtpe_qa.readload` genera una carga por servicio y dataset,
  `reads-<servicio>-<dataset>`, sin listas a mano:
  - GET con los valores del sweep del dataset;
  - POST de lectura con cuerpos plantilla;
  - endpoints cuyo único resultado en los datasets es un error, medidos en ese camino con el estado esperado (`negative`);
  - lo que solo parametrizan objetos propios (atributos, links, user data, conversiones de unidades), con un fixture
    pequeño con run tag creado antes de la carga y borrado después; nunca bajo carga.

  No se envían los fallos conocidos del tenant ni los huecos de cuenta. Antes de k6, una pasada de verificación manda
  cada endpoint una vez; lo que no responde como se espera no se carga.
- Perfiles:
  - rendimiento (`baseline`): unos 0,2 rps por endpoint durante 10 min. p95/p99 por endpoint contra la línea base
    registrada con `--record-baseline` (`catalog/perf-baselines.yaml`, generado) a 1,2x.
  - carga (`stepped`): cada escalón es una ejecución de k6 con su propia puerta; el primer fallo detiene la rampa.
  - soak: tasa p95 durante 4 h, en segmentos de 50 min (el de 80 min fallo a los 65 min, 2026-12-22), con puerta de deriva.
  - spike: de p95 a la tasa más alta que pasó la carga.
  - stress (`breakpoint`): limitado al techo salvo permiso expreso.
- k6 solo acepta tasas enteras: el agente le pasa peticiones por minuto (`timeUnit` 1m). Además corre con
  `--no-usage-report`. Las métricas van por endpoint (operationId) y por etapa. No se escribe nada en Prometheus sin
  `--prom-rw`.
- `rtpe-qa load-plan` muestra el plan completo sin enviar nada: endpoints, tasas frente al presupuesto, duraciones,
  peticiones, si k6 está instalado y la ventana que evita los trabajos programados de qa2 (warm-up a las 04:45 UTC y la
  carga pequeña de evaluación a las 11:15 UTC, de lunes a viernes).
## Herramientas ejecutables, sesiones y agente en el chat (2026-11-28)

- Petición del usuario (2026-11-28): un agente que se ejecute en el mismo chat, con "piezas pequeñas" independientes
  (herramientas) para cualquier prueba en dimension, lookup, conversion, evaluation, uom y prontoui, y los flujos que
  respetan las dependencias (para crear conversiones hacen falta divisas; para crear nodos, dimensiones; etc.).
- `rtpe_qa.tools`: una herramienta por acción de negocio (crear una dimensión con sus niveles, añadir n nodos, crear
  una jerarquía, una tabla lookup, cargar sus registros, crear divisas y conversiones, crear y evaluar un método de
  precios, borrar cualquiera de ellos, health, whoami, leftovers). Cada una declara parámetros con JSON Schema,
  `requires`/`produces` (el grafo de dependencias), su herramienta de limpieza y su clase de efecto (read, write-own,
  tenant-wide, forbidden). Todas pasan por el cliente genérico: mismos guards que las recetas.
- Sesiones de prueba (`rtpe-qa session open|status|list|close`, o las herramientas MCP del mismo nombre): run tag,
  target resuelto y un ledger `runs/<tag>/ledger.jsonl` con cada llamada (operación, estado, latencia, bytes, retries,
  request/error id), cada objeto creado (2xx, cuenta, tenant, su limpieza y su DELETE) y cada borrado. El cierre limpia
  en orden inverso de creación (= orden inverso de dependencias), verifica que no queda nada (leftovers de solo lectura)
  y escribe `report.json`, `report.md` y `metrics.csv` (p50/p90/p95/p99/max por operación, tasa de error, throughput,
  tiempo de consistencia por servicio consumidor). Cada DELETE se envía una vez; si falla, el objeto sigue el flujo de
  limpieza aprobada.
- Propagación: tras cada escritura la herramienta lee hasta ver el cambio (backoff 1, 2, 4... s, 60 s por defecto) y
  registra `time_to_consistency_ms`; si se pasa del límite queda un check "propagation timeout".
- Resolver de dependencias: `rtpe-qa plan-prerequisites <meta>` devuelve la cadena ordenada con parámetros sugeridos
  (escritura: mini fixture con run tag; lectura: el dataset catalogado de la cuenta, de solo lectura).
- Frentes: CLI (`rtpe-qa tools list|describe`, `rtpe-qa tool <nombre> --session <tag> --set k=v [--live]`) y servidor
  MCP por stdio (`rtpe-qa mcp`, `.mcp.json`) para Copilot, VS Code y Claude Code. Skill: `.claude/skills/rtpe-qa/SKILL.md`
  con referencias generadas desde el código (`rtpe-qa skill generate`; un test comprueba que coinciden).
- Decisiones del usuario (2026-11-28), sustituyen a las anteriores donde difieren:
  - D1: llamadas en vivo en qa1 permitidas (antes: ninguna). Reproducción del 500 de DELETE /currency/id aprobada en
    rtpe-ec y rtpe-ec2 (qa2), control-developers (qa1), company-p y smoke-test (qa2 y qa1, solo el paso 1); nunca en
    Global_Platform_QE. Crear divisas sigue restringido fuera de esa reproducción (`catalog/approvals.yaml`).
  - D2: operaciones de todo el tenant solo en los tenants RTPE-EC de qa2, con snapshot antes y restauración al final:
    configuración de la dimensión de producto e invalidación de caché (`ec_tenant_wide` en
    `catalog/generic-client.yaml`). En el resto siguen excluidas.
  - D3: borrados entre llamadas de herramientas de la misma sesión, si el ledger prueba que la sesión creó el objeto
    (2xx, misma cuenta y tenant). Los objetivos nunca salen de listas ni búsquedas.
  - D4: la suite de UI se autentica una vez, de forma interactiva, en un navegador visible; el estado queda en
    `.tmp/ui-auth/` (ignorado por git; es una credencial).
  - D5: skill en el repo y personal; la instalación personal la ejecuta el usuario (`rtpe-qa skill install --personal
    --yes`): el agente nunca escribe fuera del repo.
- Tenants (`policy` en `catalog/service-accounts.yaml`, `rtpe_qa.tools.tenancy`): control-developers es el de por
  defecto en qa1 y qa2 y corre smoke y pruebas pequeñas sin preguntar (carga de más de 5 min o alta: preguntar; el
  límite de pruebas largas es 5 min para esta cuenta). global-platform-qe, company-p y smoke-test piden una aprobación
  nueva antes de cada uso (`catalog/approvals.yaml`). rtpe-ec, rtpe-ec2 y rtpe-ec3 (solo qa2) aceptan cualquier prueba;
  una cuenta EC por ejecución concurrente (lock).
- Hallazgos de la misión de conversion (2026-11-28):
  - qa1 y qa2 comparten un solo conjunto de datos (`realm-twins-share-data`): en Control Developers las listas de
    dimension, evaluation, conversion y uom son idénticas byte a byte en ambos realms y lo que se crea en uno se lee en
    el otro; qa1s1 entra por Cloudflare y staging directo a clp-staging-usc. Escribir en qa1 es escribir en los datos de
    qa2. Que compartan cómputo no está verificado: qa1s1 tiene su propio clúster (Prometheus propio, 9 nodos, namespaces
    pods1/podppss1); la comprobación de solo lectura en Prometheus no pudo hacerse porque desde esta red Cloudflare y
    BIG-IP bloquean Prometheus y Grafana (403). Para confirmar un fallo de producto se usa otro tenant (RTPE-EC en qa2),
    nunca el realm gemelo. Decisión del usuario (2026-11-28): qa1 se puede usar para crear y borrar datos con pruebas
    smoke, sin carga (`writes: smoke` en `catalog/realms.yaml`, `rtpe_qa.pause`): los flujos pequeños del agente
    (crear -> evaluar -> borrar; sesiones de herramientas y recetas de las suites smoke, e2e y functional, como mucho 100
    elementos por lista o count) y el escenario smoke de la suite k6; ni carga, ni sondas de seguridad de escritura, ni
    otros escritores externos. Las lecturas y los dry runs no cambian. Sustituye al "solo lecturas" provisional.
    Actualización (decisión del usuario del 2026-12-01): en qa1 puede y debe haber carga para validar sus servicios; las
    escrituras siguen siendo de tamaño smoke (`load: all` en `catalog/realms.yaml`).
  - DELETE /currency/id (`conversion-delete-currency-500`): en RTPE-EC (610 divisas) todos los borrados tardan 0,6-1 s
    (7 de 7). En Control Developers (10.257 divisas), por qa1 se borraron 3 de 4 divisas del agente en 15,8-17,7 s y
    QA202611281624WB5D_C1 respondió 500 tras ~5,3 s en los dos intentos; por qa2 la única divisa probada
    (QA202611272317CRRZ_C) respondió 500 tras ~5,3 s en los dos intentos. Ambas se quedan. Depende de los datos del
    tenant y se ve por las dos entradas; las formas probadas no explican qué divisa toma ese camino. El equipo de
    conversion tiene los error ids. Las recetas que crean divisas (e2e-mini, lifecycle-conversion-currencies) corren
    solo con rtpe-ec en qa2 (`unblocked_for`). Los códigos de divisa no se pueden borrar
    (`conversion-currency-code-undeletable`): sus pasos quedan en el ciclo bloqueado `conversion-currency-codes`.
  - Métricas de herramientas: `wall_ms` = servicio + token + esperas de propagación + trabajo local; las specs se
    parsean con CSafeLoader y quedan en caché en `.tmp/spec-cache` (de 3,6 s a 0,6 s por proceso).
- Misión uom (2026-11-28, cuentas EC en qa2): herramientas de categorías, unidades, dimensión de producto (D2: snapshot,
  configuración propia y restauración al cerrar; si el tenant ya tiene una, se rechaza porque su valor no se puede leer)
  y UoM de producto. Con una dimensión de producto propia el flujo completo pasa en RTPE-EC-2 (crear, actualizar,
  resolver y borrar UoM de producto). Hallazgos: el borrado por lotes de unidades responde 500 en tres tenants (bug de
  producto); crear categorías responde 500 en RTPE-EC con y sin dimensión de producto y se cuelga en RTPE-EC-2 sin ella
  (depende de los datos del tenant); la búsqueda de productos con 500 no se reproduce. uom ve una dimensión de producto
  nueva a los 4-34 s y no tiene ruta de caché.
- Misión prontoui: herramientas bff_* con comprobación de contenido (versión, analítica, menús, recursos, lista de
  tablas, búsqueda y evaluación por el gateway, dimensión). /gateway/lookup da 500 solo en Control Developers. La
  búsqueda por el gateway entra en el ciclo dimension-index (EC). Hallazgo menor: la clave de recursos
  "Pillar.HeaderBar." vacía. Suite de UI (`rtpe_qa.ui`, Edge con Python Playwright, extra `ui`): `rtpe-qa ui login`
  abre Edge para que el usuario inicie sesión una vez; `rtpe-qa ui run --live` revisa la página Lookup. Pendiente: el
  inicio de sesión del usuario.
- Más herramientas (59 en total): renombrar y borrar nodos, atributos, índice (EC), actualizar y borrar registros,
  vínculos, actualizar métodos, catálogo de fórmulas, datos de usuario. `ToolContext.claim` permite que un upsert por
  ruta cree un nombre con la etiqueta exacta de la sesión.
- Inventario de los scripts locales de `C:\RAFA\SCRIPTS\K6` (`rtpe-qa inventory --local-k6`,
  `catalog/local-k6.yaml`): 266 scripts; los archivos con tokens no se leen. Casi todas sus operaciones ya las envía
  alguna herramienta.

## Re-verificaciones, herramientas de metadatos y unidades, códigos de divisa (2026-11-30)

Detalle, corridas y cifras en `docs/work-log-2026-11-30.md`.
- Re-verificaciones en qa2: las 24 operaciones `dimension.updateAttributeValue*` (antes `warn` por un 415 de text/plain)
  pasan 96 de 96 sondas de seguridad (`security --operations --match`). El escenario smoke de la suite k6 corre en
  vivo solo con rtpe-ec (crea y borra divisas, que siguen restringidas; queda por encima de lo que la decisión de qa1
  listaba): 31 de 31 checks y un informe por operación (`k6-suite`). Las tres herramientas que fallaron por espera
  pasan; `evaluate_price_items` ya no envía `on` salvo que se pida (`on=<fecha>` es la medianoche de ese día y una
  actualización crea una versión efectiva desde ahora: `evaluation-method-update-effective-now`).
- Herramientas nuevas (83 en total): etiquetas (dimensión, nivel, nodo, atributo; la dimensión por nombre o por id),
  versiones de dimensión (solo EC), datasets de nivel, mover nodos, renombrar dimensión y tabla (el ledger sigue el
  nombre nuevo), credenciales y preprocesadores de evaluation (solo EC; los valores son siempre marcadores) y las 8 de
  unidades de conversion (solo company-p tiene el permiso; validadas en vivo una vez con la aprobación de un solo uso
  `conversion-units-tools-companyp`, del usuario).
- Etiquetas: la causa de `dimension-delete-label-500` es que una dimensión creada sin `locales` solo declara su locale
  por defecto: la etiqueta `es` se acepta con 204 y se descarta, y su DELETE da 500. Con `locales [en, es]` los borrados
  dan 204 (el fixture de los ciclos ya los declara). Hallazgo nuevo `dimension-label-delete-stale-reads`: tras un DELETE
  204, las lecturas con HIGHEST alternan durante unos 5 min entre las etiquetas actuales y un conjunto viejo que aún tiene
  las borradas (Control Developers y RTPE-EC). `delete_label` relee 3 veces y lo informa.
- Decisión del usuario (2026-11-30): los códigos de divisa se prueban en RTPE-EC aceptando que cada ejecución deja un
  código permanente. `lifecycle-conversion-currency-codes` corre solo con rtpe-ec en qa2; la comprobación de restos
  informa ese código como resto permanente aceptado (no como fallo) solo si el informe de esa ejecución registra su
  creación 2xx con la misma cuenta y realm. Se ejecutó una vez (QA202611301609Z4ZJ). La lista de códigos también lleva el
  id de la divisa (ya borrada) a la que apunta el código: la comprobación lee solo los códigos.

## Cargas cortas de lectura y variantes de ruta de dimension (2026-11-30, noche)

Detalle, corridas y cifras en `docs/work-log-2026-11-30.md` (segunda parte).
- Pedido del usuario (formulario, ~17:00 UTC): cargas cortas para verificar carga y performance de las lecturas con
  control-developers en qa2, un servicio a la vez, 5 min como máximo por corrida y tasa baja; y herramientas para las
  variantes de dimension que solo cubrían las recetas. Después (~21:10 UTC) aprobó cuatro corridas de performance
  (perfil `baseline`, 0,2 rps por endpoint, 5 min) para conversion, dimension, lookup y uom; prontoui no.
- Perfil nuevo `short`: la tasa p95 (nunca más) durante 5 min. Cada perfil declara las columnas que verifica (`types`):
  un veredicto por endpoint y tipo (`load:<workload>@<tipo>` en `catalog/verified-live.yaml`) cuenta solo en su
  columna; soak/spike/stress queda sin verificar (necesita carga larga o alta).
- Resultado (≈50 min de carga en 11 corridas, todas pasan salvo la primera de dimension, abortada por un error
  nuestro): carga verificada 0 → 191 operaciones y performance 0 → 170; primeras líneas base en
  `catalog/perf-baselines.yaml`. Ningún fallo del producto bajo carga.
- Arreglos de nuestras herramientas: k6 no enviaba `Accept-Encoding` (el listUom de Control Developers pesa 3,56 MB sin
  comprimir y 0,23 MB con gzip); las lecturas por lote de nodos (formulario) salían como JSON; `verified --record` fallaba
  con el `targets.json` de las corridas.
- Herramientas de dimension: cada una llega a todas las variantes de ruta del spec con `by=name|id` o `address` por
  objeto; sin `level`, las herramientas de nodos usan las rutas a nivel de dimensión. 5 herramientas nuevas (88 en
  total): borrar valores de atributo, renombrar y borrar niveles, renombrar y borrar definiciones de atributo. 293 de las
  301 operaciones elegibles de dimension tienen herramienta propia, todas verificadas en vivo (control-developers y
  rtpe-ec, 0 restos).
- Aprendido en vivo: `GET .../hierarchies` es la jerarquía por defecto, no una lista (404 DIM-010006 si no hay una
  configurada, aunque la dimensión tenga jerarquías: `dimension-default-hierarchy-404`); un valor de atributo borrado se
  lee con 204 (como dice el spec); una tabla y un vínculo de lookup borrados se leen con 200 hasta ~2 min
  (`lookup-deleted-table-read-lag`).

## Comparación del lado del servidor (2026-12-01)

Detalle, consultas y cifras en `docs/work-log-2026-12-01.md`.
- Causa de que `rtpe-qa compare` diera todo "inactivo": leía el Prometheus equivocado. Desde la red del agente los hosts
  de qa2 (`*.staging.proscloud.com`) los sirve el clúster de qa1s1 (`prometheus.qa1s1.congacloud.com`, namespace
  podppss1): durante QA202611302136GQYP el contador de peticiones Jetty de evaluation subió +29,3 req/s (k6 envió 27,6) y
  durante QA2026113022056M98 el de dimension +19,6 (18,3). PrometheusAKSQA2 (clúster qa2usc, pod/podpps) no se movió en
  ninguna de las 11 ventanas; ahí se ve la carga de los pipelines de ADO. Además PrometheusAKSQA2 raspa cada pod dos
  veces: las consultas ahora toman un valor por pod.
- `rtpe-qa compare --run <testid>`: la ventana de k6 de una corrida contra la misma ventana un día antes; comprueba que el
  aumento de peticiones del servidor coincide con lo enviado (o dice que queda dentro del ruido) y da p95/p99, 5xx, CPU,
  throttling y reinicios del servidor junto a los del cliente (`runs/<testid>/compare-server.json|md`). k6 cuenta los 5xx
  del lado del cliente (`rtpe_http_5xx`).
- Resultado de las 11 corridas del 2026-11-30: 7 coinciden (conversion, lookup, evaluation y dimension, también las de
  1 rps); uom y pronto-ui no exponen métricas de peticiones (solo CPU); la corrida abortada de dimension duró 32 s,
  demasiado poco. Sin 5xx, sin throttling, sin reinicios. La latencia del servidor es mucho menor que la del cliente
  (evaluation p99 52 ms frente a 241 ms; conversion p95 344 ms frente a 4,4 s sin gzip): el resto es red y F5.
- `jetty-5xx-metric-misses-mapped-errors` queda retirado: en el clúster que sirve las peticiones, el contador de 5xx de
  lookup sube con cada 500 conocido de `GET /table`.
- Al buscar el clúster, una consulta de solo lectura (CPU de dos contenedores, en dos instantes) llegó a todas las fuentes
  de datos de Grafana, también las de preview y producción. Después se leyó dos veces la vista global `usc-prometheus`:
  un recuento de objetivos de evaluation en podpps por clúster y entorno (la respuesta incluye los de producción) y las
  etiquetas, sin valores, de los objetivos que no son de producción (entre ellos los de US1 Preview). No se guardó nada;
  desde ahí solo se leyeron los Prometheus de qa1 y qa2.
## Una herramienta para cada endpoint elegible (2026-12-01)

Pedido del usuario: herramientas para los 70 endpoints que solo cubrían las recetas, validadas en vivo (control-developers;
rtpe-ec para lo disruptivo y las divisas). Detalle en `docs/work-log-2026-12-01.md`, parte B.
- Diseño: primero parámetros de direccionamiento en las herramientas que ya existían (`by` nombre o id, `address`, `mode`,
  `what`, `service`, `source`), y una herramienta nueva solo para una acción que ninguna tenía. Nueve nuevas (88 → 97):
  `read_lookup_table`, `update_lookup_table`, `update_link`, `rename_pricing_method`, `read_evaluation_configuration`,
  `scale_request`, `update_uom`, `update_hierarchy_levels` y `upsert_currency_code`.
- Resultado: los 456 endpoints elegibles tienen herramienta propia (antes 386) y 454 se verificaron en vivo con ella
  (antes 377). Tres sesiones en qa2: QA202612011551Y3OW (control-developers, 76 llamadas de herramienta, 150 peticiones,
  ningún 5xx), QA202612011559DS5K (rtpe-ec: divisas, pares, el código) y QA202612011605ZM7D (datos de usuario de uom y
  prontoui). Limpieza completa, 0 restos; el código QA202612011559DS5K_K queda como resto permanente aceptado.
- Respuestas documentadas que las herramientas esperan y dan por conocidas: altas de un solo registro de lookup (400
  HVS-004047, no se escribe nada), altas de nodo sin nivel (400 DIM-001207, sondeo opcional `dimension_route`), rutas de
  escala (no hay componente: 400 EVAL-018002 y error por elemento en el lote; la herramienta dice que mide el camino de
  error), límites de iteración sin configurar (404 EVAL-016011). La lista de credenciales devuelve los valores: la
  herramienta guarda solo el recuento y los nombres con la etiqueta de la sesión.
- Nuevo comportamiento observado: `uom-version-application-only` (el `/version` de uom solo da el nombre de la
  aplicación). Ampliado: `lookup-exact-segment-key-type` (las rutas por id de tabla aceptan nameKey).
- Arreglos del marco hallados en vivo: `${tag}` en las claves de un objeto (p. ej. `expected` de `fetch_conversions`) no
  se sustituía; la comprobación "no se escribió nada" de un alta rechazada miraba una clave que la sesión ya había
  cargado; el informe de cierre muestra los restos permanentes aceptados.

## Carga en qa1, presupuestos del clúster que sirve y comprobación de ruta (2026-12-01, tarde)

Pedido del usuario (verbatim): "no se si es esperado.. pero tu debes tener la caacidad de probar y validar tambien esos
escenarios". Respuestas de su formulario: carga desde esta red, "cambiemos la regla.. si puede y debe haber carga en qa1
para validar sus srevicio"; ¿es esperado que qa2 lo sirvan los pods de qa1s1?, "No lo sé". Detalle en
`docs/work-log-2026-12-01.md`, parte C.
- Regla (decisión del usuario del 2026-12-01): en qa1 se permite carga, y se quiere, para validar sus servicios; sustituye
  a "sin carga en qa1" del 2026-11-28. Siguen los límites generales: con control-developers, corridas de 5 min o menos que
  no sean carga alta no piden aprobación; lo más largo o más alto necesita el pedido explícito del usuario
  (`--allow-long`). Las escrituras en qa1 siguen siendo de tamaño smoke (100 elementos por llamada). En código:
  `load: all` en `catalog/realms.yaml` y `rtpe_qa.pause` (`load_mode`); las escrituras de los fixtures de carga (crear
  antes, borrar después, nunca bajo carga) se permiten en qa1. Se retira la instrucción provisional del coordinador.
- Presupuestos según el clúster que sirve: `rtpe_qa.routing` resuelve, para el origen (`local` = esta máquina, `ado` = un
  agente de ADO con `TF_BUILD`), qué clúster y namespace sirven cada entrada (los hosts de un realm para un namespace),
  con lo medido en `catalog/serving.yaml`, o el clúster propio del realm si no hay medida. `load-plan`, `load`, el
  planificador y `compare` usan la capacidad de ese clúster y lo imprimen ("budget from", "served by"). Desde aquí, qa2
  usa la capacidad de qa1s1: dimension en podppss1 empieza en 6 rps con techo 18,9; evaluation empieza en 23.
- Comprobación de ruta (`rtpe-qa route-check --realm qa1|qa2 --namespace POD|PODPPS [--service ...] --live --record`):
  ráfaga de marcas de solo lectura sobre dataset1 (GETs de valores del dataset y un nombre con la etiqueta de la corrida
  que responde 404), como mucho 2 min y 5 rps por servicio (lookup 1 rps y evaluation 1,5 rps: el techo más bajo de los
  despliegues a los que podría llegar). Después lee en qa1s1 y PrometheusAKSQA2 los contadores Jetty de cada despliegue
  candidato (GETs y 4xx: el canal propio de la marca) y, para uom y pronto-ui, los bytes que transmiten sus pods (no
  tienen contadores de peticiones; /resources va sin comprimir, ~80 KB). La ventana se compara con la mediana de seis
  ventanas iguales anteriores. Cuenta exacta: diferencia del contador entre los extremos de la ventana (increase()
  extrapolaba hasta +55 % con el raspado de 60 s de qa1s1). Un candidato cuyas peticiones suben sin GETs ni 4xx recibió
  tráfico de otro, no la marca, y se informa aparte.
- Resultado desde esta red (2026-12-01, 17:30-17:49 UTC, conversion, dimension, evaluation, lookup y, por PODPPS, uom y
  pronto-ui): qa2 PODPPS -> qa1s1 podppss1 (QA2026120117306UCX), qa2 POD -> qa1s1 pods1 (QA202612011736R0QD), qa1 PODPPS
  -> qa1s1 podppss1 (QA202612011741T2TW), qa1 POD -> qa1s1 pods1 (QA202612011745GNXL). Coincidencias 0,88-1,10 de lo
  enviado; ningún candidato de qa2usc se movió. Durante la última, evaluation en qa1s1 podppss1 recibió +188 peticiones
  de otro (POST: GETs +3, 4xx +0).
- Registro: cada informe de corrida y de sesión de herramientas guarda `serving` ("Served by"); `catalog/verified-live.yaml`
  guarda `served_by` y `serving_basis` por corrida (medido, inferido una vez para las corridas anteriores a la
  comprobación, o nominal); la matriz tiene "Verified live per serving cluster": todo lo verificado hasta hoy corrió en
  qa1s1, nada en qa2usc.
- Pipeline de ADO: `TEST=route-check`, `TEST=load-plan`, lecturas con `LOAD_SERVICE` y los perfiles `short` y
  `baseline`, comparación del servidor después de una carga en vivo, `POOL` (por defecto azure-docker-amd64-v2, donde
  corren las cargas diarias de qa2) y k6 copiado de la imagen que usan esas cargas. Cómo registrarlo y usarlo:
  `pipelines/README.md`. El agente no crea, cambia ni lanza nada en ADO.
- qa1 bajo carga (2026-12-01, 18:19-19:17 UTC; control-developers, hosts PODPPS de qa1 servidos por qa1s1 podppss1,
  dataset1 de solo lectura): 11 corridas, 49 min de carga, una a la vez y de 5 min o menos. Carga (`short`) a la tasa
  p95 de qa1s1 (conversion 1, dimension 6, evaluation 23, lookup 1, uom 1, pronto-ui 1 rps); performance a 0,2 rps por
  endpoint donde queda por debajo de la mitad del techo (conversion 3 rps, lookup 2,4; evaluation sale de su corrida
  corta). Donde no (dimension, uom, pronto-ui), una tasa uniforme más baja no daría a ningún endpoint las 50 muestras
  de un veredicto: `--max-endpoints N` carga N endpoints del dataset a 0,2 rps cada uno, sin fixture (dimension 47 a
  9,4 rps, uom y pronto-ui 12 a 2,4 rps). El primer preflight dio INCONCLUSIVE solo por el establecimiento de la
  conexión en la primera petición de cada serie (550-850 ms por el borde de qa1s1, luego ~110 ms); ahora cada serie
  empieza con una petición de calentamiento que no se mide, y el segundo dio OK (CoV 0,03).
- Resultado: 10 de 11 corridas pasan sus puertas; ningún 5xx bajo carga, sin fallos de autenticación, fixtures borrados
  y 0 restos. Lado del servidor (Prometheus de qa1s1, misma ventana del 2026-11-30): las 7 corridas de conversion,
  dimension, evaluation y lookup coinciden con lo enviado, sin 5xx, throttling como mucho 0,1 %, sin reinicios. La
  performance de pronto-ui con 12 endpoints falló su puerta por 4 respuestas sin HTTP (EOF) en 5 s, sin reinicio
  (`prontoui-transport-eof-burst`, en observación); uom `SearchProduct` dio un 500 aislado en la pasada de verificación
  (`uom-search-product-500`, otra vez; 5 reintentos con 200). Verificadas en vivo: carga 191 -> 190 (el 500 aislado),
  performance 170 -> 179 (los primeros 9 de pronto-ui); 191 operaciones tienen ahora clúster medido (qa1s1). Las
  primeras líneas base de performance de qa1s1 quedaron en `catalog/perf-baselines.yaml`.

## Los 71 endpoints sin veredicto de performance en qa1 (2026-12-02)

Pedido del usuario (opción elegida en el formulario del coordinador, verbatim): "Cubrir los 71 endpoints sin veredicto
de performance en qa1 (lecturas de atributos de dimension con fixture, rutas de búsqueda, re-chequeo de prontoui):
corridas de 5 min como máximo con control-developers". Detalle en `docs/work-log-2026-12-01.md`, parte E.
- Herramientas: `rtpe-qa load --match REGEX` elige los endpoints de un workload por operationId (el fixture solo corre
  si alguna de sus lecturas está elegida), para partir un servicio en varias corridas a 0,2 rps por endpoint bajo la
  mitad del techo. El fixture de uom crea una categoría con su unidad base (GetUomCategoryById y GetUomById; borrar la
  categoría borra la unidad); CompanyP conserva solo los datos de usuario (su alta de categoría da 500). `ec-lists`: las
  cuentas EC no tienen dataset catalogado, así que sus workloads de lookup y pronto-ui leen solo lo que no lleva valores
  (las listas del tenant). Las líneas base se fusionan: una corrida actualiza solo lo que midió.
- Corridas (25 min de carga, 5 de 5 min, una por vez): dimension 42 lecturas de atributos con fixture (8,4 rps) y 12
  rutas de búsqueda (2,4 rps); uom 4 (0,8 rps, fixture con categoría propia); lookup `GET /table` con RTPE-EC por qa2
  (0,2 rps); pronto-ui 12 (2,4 rps, incluida la nueva comprobación de los 3 del corte EOF). Todas pasan: 0 5xx, 0
  respuestas inesperadas, fixtures borrados y 0 restos. Lado del servidor: las de dimension coinciden en qa1s1.
- Resultado: performance verificada 179 -> 194 (lookup 13 de 13, uom 14 de 14, pronto-ui 21 de 22); de los 71 quedan 2
  sin veredicto en qa1, los dos por el 500 conocido de Control Developers (lookup `GET /table`, que sí tiene veredicto
  con RTPE-EC, y pronto-ui `getLookups`). El corte EOF no se repitió. `searchAdvanced*` mide el 404 documentado.
- Hallazgo (`serving-cluster-depends-on-tenant`): la corrida de RTPE-EC no apareció en qa1s1 sino en qa2usc (+0,21 req/s
  por 0,28 enviados, p95 del servidor de 1 a 45 ms), mientras todo lo de Control Developers por los mismos hosts llega a
  qa1s1: el enrutamiento depende del tenant. El agente ahora guarda cada medición por tenant, usa para los demás el
  clúster propio del realm y el presupuesto más estricto (una carga EC en qa2 habría usado el techo de evaluation de
  qa1s1, 231,5 rps, en lugar del de qa2usc, 106,3), y verified-live toma primero la comparación de la propia corrida.
- Prometheus respondió 403 desde esta red de 02:06 a 02:22 UTC (los dos a la vez); tres reanálisis de rutas
  reemplazaron en ese rato sus informes locales con "no se pudo leer ningún clúster": corregido (un reanálisis sin
  lecturas ya no reemplaza el anterior) y recuperados al volver el acceso, con los mismos resultados.

## El enrutamiento sigue al tenant: confirmado (2026-12-02)

Decisión del coordinador (no es una aprobación nueva del usuario), dentro del pedido del usuario del 2026-12-01 ("tu
debes tener la capacidad de probar y validar también esos escenarios"); las cuentas RTPE-EC aceptan cualquier prueba.
Detalle en `docs/work-log-2026-12-01.md`, parte F.
- Herramienta: `rtpe-qa route-check --marker own-lists` (por defecto para una cuenta sin dataset, como las RTPE-EC) marca
  con elementos de las listas propias del tenant: antes de la ráfaga lee una vez la lista de divisas, dimensiones,
  métodos y tablas y toma el primer elemento sin etiqueta de corrida, más el 404 con la etiqueta de la corrida; nunca un
  valor de dataset1. Un fallo conocido del tenant no se lee (el `GET /table` de Control Developers: solo el 404).
- Corridas (desde esta computadora, 02:39-03:01 UTC, cinco ráfagas de lectura de 2 min a 12,5 rps): rtpe-ec por qa2
  PODPPS -> qa2usc podpps (recibido/enviado 1,00, 1,00, 1,05, 1,03); rtpe-ec por qa2 POD -> qa2usc pod (1,00, 1,00, 1,02,
  1,04); rtpe-ec2 por qa2 PODPPS -> qa2usc podpps (1,00, 1,00, 1,00, 0,94); rtpe-ec3 por qa2 PODPPS -> qa2usc podpps
  (1,00, 1,00, 1,02, 1,03); control en la misma hora, control-developers por qa2 PODPPS -> qa1s1 podppss1 (1,00, 1,00,
  1,00, 1,14). Los demás candidatos quedaron planos. Sin escrituras, sin restos.
- Conclusión: `serving-cluster-depends-on-tenant` confirmado; lo más probable es que el borde o el gateway enrute por
  tenant (sin confirmar por el equipo de plataforma). qa2usc se valida desde esta red con las cuentas EC y sus
  presupuestos de carga en qa2 son los de qa2usc (p. ej. dimension PODPPS de 1 / 18,9 a 1 / 219,5 rps; evaluation de 23
  a 29 rps de inicio); el pipeline de ADO queda para los tenants que aquí llegan a qa1s1 y para la red de los agentes.
- `catalog/serving.yaml` sigue por tenant y entrada, y además guarda cada entorno medido (`environments`) y de qué
  comprobación viene cada servicio que la última no envió (`services_from`). Un servicio que las comprobaciones del
  tenant nunca enviaron no está medido para él (uom y pronto-ui para RTPE-EC: presupuesto más estricto).
- verified-live: `served_by` sale primero de la comparación del servidor de la propia corrida, después de una
  comprobación de ruta de su tenant y su entrada (la última anterior a la corrida o, si no hay, la primera posterior:
  "measured (route-check <corrida>)", con `serving_unmeasured` para los servicios que no envió) y si no, nominal. 57 de
  81 corridas quedan medidas por una comprobación de ruta, 10 por su comparación y 14 nominales (todas de company-p).
  En la matriz, verificado (medido) por clúster: qa1s1 pasa a tener todo medido (por ejemplo dimension 301 (101) -> 301
  (301)); qa2usc pasa de 1 medido a 87 (conversion 11, dimension 52, evaluation 17, lookup 7; uom y pronto-ui 0).

## Validación de qa2usc con las cuentas EC (2026-12-02)

Pedido del usuario (lo transmitió el coordinador): "Validar qa2usc con las cuentas EC: smoke, funcional, e2e, seguridad y
cargas cortas de 5 min como máximo (presupuesto de qa2usc), fuera de las ventanas de las pipelines diarias. RTPE-EC no
tiene dataset1, así que usaría sus propios datos con run tag". Detalle en `docs/work-log-2026-12-02.md`.
- Ventanas de las pipelines diarias (las leyó el coordinador en ADO, RtpeDevops, `master`, 2026-11-30 a 12-02): días
  laborables 04:40-13:00 y 14:00-15:10 UTC en qa2usc. Están en `catalog/load-reads.yaml` (`window.busy_utc`) y las aplica
  `rtpe_qa.quiet`: una carga, una comprobación de ruta o una carga planificada en vivo que pueda caer en qa2usc se
  rechaza dentro de ellas; antes se leen las series k6 propias de las pipelines (escriben en PrometheusAKSQA2 con la
  etiqueta `pipeline`) y las rps y la CPU de qa2usc contra la última noche tranquila (`rtpe-qa quiet-check`), y una carga
  se aborta como no concluyente si arranca una pipeline. Las demás corridas en vivo de qa2usc también van fuera.
- Datos propios de RTPE-EC (`ec-own`): fixtures con etiqueta de corrida (dimension de dos niveles, nodos, atributo,
  tabla con registros, método, vínculo, datos de usuario) y lecturas de las listas propias del tenant; nunca valores de
  dataset1. Los registros usan como valor la primera divisa de la lista del tenant (no hay códigos ISO: CUR-AAAAA-1,
  DIM51, DIM11), solo lectura. `rtpe-qa sweep --fixture ec_own`, `rtpe-qa load --dataset ec-own`.
- Resultados por clúster: `catalog/verified-live.yaml` guarda el último resultado por operación en cada clúster
  (`clusters`), y la matriz muestra verificado (medido) por clúster y tipo de prueba.
- Cobertura de herramientas en qa2usc: se repitieron (`rtpe-qa session replay`) las sesiones de Control Developers que
  verificaron las herramientas en qa1s1, con la etiqueta de corrida cambiada y sin tocar objetos de dataset.
- Corridas de 13:00 a 13:55 UTC (ventana tranquila): 11 recetas de ciclo de vida y e2e-mini con rtpe-ec, una con rtpe-ec2,
  barrido de contrato sobre el fixture propio, S1-S11, 12 repeticiones de sesiones (una en rtpe-ec3) y comprobaciones de
  ruta de uom y pronto-ui (qa2usc podpps, por bytes) y de las sondas sin token y con token mal formado (qa2usc podpps:
  las sondas S1/S2 por operación de Control Developers validaron qa2usc).
- Hallazgos: `evaluation-supporting-info-500-rtpe-ec-3` (getGuidanceSupportInfo 500 solo en RTPE-EC-3; 200 en RTPE-EC en
  el mismo clúster), `prontoui-lookup-list-items-without-structure` (contrato), `security-probes-land-on-the-realm-cluster`
  (sin token, token mal formado o JWT sin firma: el clúster propio del realm, qa2usc, también para Control Developers; un
  token firmado de otro servicio sigue a su tenant: el enrutador lee el tenant de un token válido);
  `dimension-delete-label-500` también en qa2usc (no es diferencia de clúster). No apareció ninguna diferencia entre
  clústeres. Hueco de cuenta: las rutas de unidades de conversion responden 403 a rtpe-ec, rtpe-ec2 y rtpe-ec3.
- Incidente: el primer S1-S11 usó smoke-test para S5 (un token y tres GET de solo lectura, 404) por un valor antiguo del
  catálogo; también todas las corridas anteriores de `rtpe-qa security`. Corregido: S5 usa la primera cuenta de otro
  tenant que no necesita aprobación (control-developers o rtpe-ec).
- Cargas cortas (15:59-17:10 UTC, ventana tranquila): rtpe-ec con sus datos propios (`--dataset ec-own`: el fixture
  `ec_own` creado antes de cada corrida y borrado después), una por servicio a la vez, comprobación de calma antes de
  cada una, 5 min como máximo, presupuestos de qa2usc. Carga al p95 de inicio de qa2usc (evaluation 29 rps, el resto 1
  rps) y performance a 0,2 rps por endpoint bajo la mitad del techo (pronto-ui en dos subconjuntos). 13 corridas, 53 min:
  0 % de respuestas inesperadas, sin 5xx; del lado del servidor (PrometheusAKSQA2) lo añadido coincide con lo enviado,
  p95 5-44 ms, p99 6-123 ms, CPU +0,09 núcleos como mucho, sin throttling ni reinicios (pronto-ui solo tiene CPU).
  En qa2usc, carga y performance pasan de 0 y 1 a 172 operaciones medidas. Dos fallos de la primera corrida eran de
  nuestra carga (las lecturas de datos propios solo aceptaban 2xx, y RTPE-EC no tiene límites de iteración ni el método
  del fixture preprocesador: los 404 documentados); corregido y medido de nuevo (3 min).
- Aprobación antes de cada uso en todos los caminos en vivo (instrucción del coordinador, 2026-12-02, tras el
  incidente de S5): antes solo las sesiones de herramientas comprobaban la política. Ahora la regla vive en
  `tenancy.check_live_use` y la puerta es `rtpe_qa.auth.authorize`, por la que pasa toda entrega de credenciales: cada
  petición de token y la clave que reciben k6, los scripts heredados y Playwright. Una cuenta con `ask_before: always`
  (company-p, global-platform-qe, smoke-test) no envía nada sin `--approval <id>` de `catalog/approvals.yaml` que cubra la
  cuenta, el realm y el comando (`commands`: `sweep`, `recipe:<nombre>`, `security:operations`, `load:<servicio>`...) o,
  en una sesión, la herramienta (`tools`); una aprobación de un solo uso la gasta la primera corrida en vivo. Los
  comandos en vivo se detienen en la puerta justo después de resolver el destino; una corrida en seco planifica e imprime
  `approval : NEEDED`. Ningún valor por defecto elige esas cuentas (selección de cuenta, planificador, recetas con hueco
  de cuenta, Playwright en qa1): si no queda otra, el comando dice que hace falta la aprobación del usuario.
