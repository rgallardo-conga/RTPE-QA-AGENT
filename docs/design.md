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
- k6 anterior: tools/k6 (RTPE, RTPE-E2E, UOM-E2E y escenarios por servicio).
- Playwright API: tools/playwright/RTPE-API-Test-Suite (lista permitida de realms por nivel safe/preview/prod).
- Pipelines ADO: pronto-azure-devops/azure-devops/pipelines/load-testing/qa2usc.

## Observabilidad
- Prometheus: k6 ya escribe con remote write (p75, p90, p95, p99, avg, min, max). Es la fuente de baselines por build.
- Loki: logs de errores por ventana de tiempo o correlation-id.
- Grafana: dashboards y contexto.

## Seguridad (reglas del agente)
1. DRY_RUN=true por defecto. Siempre ensayar primero y mostrar tenant, realm y service account resueltos.
2. Realms solo desde `catalog/realms.yaml`. preview requiere ALLOW_PREVIEW=true y prod requiere ALLOW_PROD=true.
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
- Accesos a Prometheus, Loki y Grafana por realm (URL y token).
- Service account para qa1 y qa2: propia del agente o la de "RTPE Performance Tests".
- Realm `qa1` no está en la lista de Playwright (existe `qa1s1`); agregar con revisión.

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
| Carga | `load --profile sanity/load/stepped/spike/soak/breakpoint/b2bl3-10596` | k6 `ramping-arrival-rate` con workloads de lectura; techo de `capacity.yaml`; soak en segmentos de 80 min (vida del token) | no |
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
