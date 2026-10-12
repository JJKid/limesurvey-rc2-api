# Encontrar un límite de consultas simultáneas para importar encuestas

El programa compara cuánto tarda en consultar y validar las mismas encuestas con distintos
máximos de consultas simultáneas. Ese máximo se llama **N**. Tener 200 encuestas no implica
hacer 200 consultas a la vez: todas comparten los N lugares disponibles. A este
**ajuste de la concurrencia mediante mediciones** lo llamamos **calibración**. Entrega
tiempos, errores, comprobaciones del contenido y gráficas para decidir qué N
configurar en esa instalación. Primero prueba varios valores con una parte de las
encuestas. Después vuelve a comparar los tres valores elegidos con las restantes;
a esos valores de N seleccionados para volver a medir los llamamos **candidatos**.

Esta guía explica cómo preparar la medición, ejecutarla y leer sus resultados. En el [reporte profesional](https://github.com/JJKid/reporteFormBuilder),
2.5 introduce brevemente USL y 4.8 explica el control de consultas y los resultados observados.
El Anexo F identifica esta documentación técnica y los registros originales. La fórmula,
el procedimiento de ajuste y su análisis detallado se conservan aquí, fuera del manuscrito.
La selección proporcional descrita aquí es la regla para nuevas campañas, no una
reclasificación de la campaña histórica.

Las consultas que ya pueden enviarse se atienden por turnos entre encuestas; este reparto se llama *round robin*.
Con N=16, las consultas de importación dirigidas a la misma dirección de LimeSurvey
comparten dieciséis lugares entre encuestas y cuentas. Si están ocupados, la siguiente
espera a que se libere uno. Redis coordina el conteo entre las instancias del adaptador
que usan el mismo Redis; los turnos se organizan dentro de cada proceso. Se reutilizan
el cargador, los reintentos y la validación de Form Builder.

La prueba lee las estructuras de LimeSurvey. No descarga respuestas de participantes ni guarda
formularios en MongoDB. No lee ni escribe la caché del adaptador; las cachés propias de LimeSurvey
siguen funcionando. Al terminar, restaura el límite anterior de Redis y no aplica automáticamente
el N que resulte más rápido. No se deben ejecutar dos calibraciones simultáneas sobre el mismo servidor.

## Cómo ejecutarlo

Use el entorno del adaptador: Python 3.12, Node para validar SurveyStructure, acceso al Redis
compartido y la configuración de servidor y credenciales descrita en el [README](../README.md).
Para el análisis hacen falta además las dependencias de `requirements-calibration.txt`. Se
instalan en el entorno de medición; no es necesario agregarlas a la aplicación de producción:

Si se usa el Compose completo, Redis no se expone al anfitrión. Abrir una sesión
**desechable de medición** en la misma red, desde la raíz de Form Builder:

```bash
docker compose run --rm --no-deps --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -v "$PWD/limesurvey-fastapi/limesurvey-rc2-api:/app" limesurvey-fastapi sh
```

Esto no reemplaza el adaptador que atiende la aplicación. La sesión comienza en `/app`,
que corresponde al código del adaptador en la computadora; los resultados escritos allí
se conservan al salir. No se necesita publicar Redis. Dentro de esa sesión, instalar una
vez las dependencias de análisis:

```bash
python -m pip install --user -r requirements-calibration.txt
```

Después ejecutar `prepare` y `run`, como se muestran abajo. Al terminar, `exit` elimina
el contenedor de medición. Si se vuelve a abrir, reinstalar esas dependencias y reanudar
con el mismo plan. La imagen de FastAPI debe estar construida y Redis activo, siguiendo
el README. En un entorno Python local ya conectado a Redis, usar `python -m pip install
-r requirements-calibration.txt` dentro de su entorno virtual, sin `--user`.

Situarse en la carpeta que contiene `scripts/calibration.py`, `requirements.txt` y
`requirements-calibration.txt`: dentro del ecosistema es
`limesurvey-fastapi/limesurvey-rc2-api`; al clonar el adaptador por separado es la raíz
de ese repositorio. La terminal debe usar el entorno Python con `requirements.txt` ya
instalado, el validador Node disponible y Redis accesible, como indica el README.
`./medicion` es una carpeta de resultados que se creará allí; no es una URL ni una
carpeta de LimeSurvey. Elegir otro nombre para cada campaña.

**Mínimos que comprueba el programa:** seis encuestas procesables, cuatro niveles de N
positivos y distintos, y tres repeticiones por fase. Para ajustar USL, la
[recomendación de Gunther](https://www.perfdynamics.com/Manifesto/USLscalability.html)
es reunir al menos seis puntos de carga; el ejemplo usa seis niveles. El porcentaje debe dejar al menos
una encuesta de cada grupo de tamaño en cada conjunto. Con seis encuestas, usar 50 %;
no todos los porcentajes son posibles para inventarios pequeños. Se requiere acceso a
la estructura de todas las encuestas del inventario y al listado usado por el monitor.

Después hay **dos comandos**: `prepare` prepara y permite revisar; `run` mide y analiza.

**1. Revisar el inventario y preparar el plan.**

```bash
python scripts/calibration.py prepare \
  --url https://ls.example.org/admin/remotecontrol --username lector \
  --search-percent 40 --levels 4 8 12 16 20 24 --max-n 32 \
  --output ./medicion
```

Sustituya servidor y usuario. Este paso sí consulta LimeSurvey: consulta y valida las encuestas
visibles para esa cuenta. Pide la contraseña sin mostrarla ni guardarla. Deja `plan.md`, que
explica lo que se medirá, y `plan.json`, con los identificadores, características y reglas exactas.
Todavía no comienza la búsqueda del mejor N.

El porcentaje se aplica a las encuestas que pudieron procesarse. En el ejemplo, 40 % va a
búsqueda y el resto a comprobación: de 150 serían 60 y 90; de 200, 80 y 120. Usar una
parte menor para explorar varios N reduce consultas; reservar la mayor parte comprueba si
los candidatos también funcionan con un conjunto más amplio. El 40 % expresa ese reparto
de trabajo; no procede de una fórmula de precisión estadística.
No hay un porcentaje oculto: `--search-percent` es obligatorio. El rango de N también se indica
expresamente; los valores del ejemplo no son un máximo válido para todo servidor.

Para reutilizar un inventario completo sin volver a consultar el servidor, añada
`--census inventario.json`. Se pueden indicar varios archivos de la misma cuenta. Si quedan
encuestas sin revisar o consultas fallidas sin resolver, el programa pide completar el
inventario antes de seleccionar. Los errores de estructura se registran aparte.

**Revisión entre ambos comandos.** Abrir `./medicion/plan.md` en un editor o ejecutar
`cat ./medicion/plan.md`. Revisar servidor y cuenta, exclusiones, tamaños, tipos ausentes,
encuestas elegidas, N, repeticiones y tiempo máximo. `prepare` genera ambos archivos:
`plan.json` contiene los datos que leerá `run`; `plan.md` es su presentación legible.
El JSON incluye servidor y cuenta, inventario y exclusiones, identificadores de ambas
listas de encuestas, tamaños, tipos, semilla, niveles, repeticiones, tiempo máximo
y reglas de selección. El programa calcula valores a partir del contenido de cada
encuesta, tanto de los datos recibidos de LimeSurvey como de su conversión a
SurveyStructure, para detectar cambios entre pruebas. Si cambió una pregunta, opción
o regla, detiene la comparación porque los tiempos ya corresponderían a trabajos
distintos. También registra la versión del código. El plan no contiene la contraseña: se solicita
al necesitar la conexión. `prepare` obtiene estos datos y fija el trabajo; `run` hace
la búsqueda y la comprobación. Son dos comandos, no los nombres de las dos fases de medición.
Sólo el JSON es necesario para ejecutar. No hay que mantener dos configuraciones ni editar
ambos archivos; si se necesitan otras opciones, volver a preparar en otra carpeta.

**2. Ejecutar el plan.**

```bash
python scripts/calibration.py run ./medicion/plan.json
```

Muestra qué conjunto se está midiendo, los N, las repeticiones y los candidatos elegidos.
Al terminar genera resultados y gráficas. No instala dependencias ni despliega cambios.

Si se pausa, revise el motivo y repita el mismo comando. Conserva las ejecuciones completas
y los intentos interrumpidos. No repite una fase que ya terminó. Cambiar el plan o el código
requiere otra carpeta de campaña: así no se mezclan condiciones distintas al reanudar.

## Cómo selecciona las encuestas y los candidatos

Las reglas se fijan antes de medir y se aplican igual a cada inventario:

1. **Separar por tamaño.** Ordena por cantidad de preguntas y subpreguntas; usa el identificador
   de encuesta para desempatar. Divide la lista en tres grupos con cantidades similares de
   encuestas: pequeñas, medianas y grandes respecto de ese inventario.
2. **Aplicar la proporción.** Calcula cuántas encuestas corresponden a búsqueda y redondea al
   entero más cercano; una mitad exacta se redondea hacia arriba. Reparte ese total entre los
   grupos en proporción a su tamaño. Asigna primero las partes enteras y después los lugares
   pendientes a los grupos con mayor parte decimal, desempatando por orden de grupo.
3. **Elegir dentro de cada grupo.** Selecciona al azar y sin repetir encuestas, usando una semilla:
   un número guardado que permite repetir la misma selección sobre el mismo inventario. Las
   restantes quedan para comprobación. Cada grupo debe aportar encuestas a ambas partes.
   El plan muestra los tipos de pregunta incluidos y ausentes; no cambia encuestas después
   de ver los tiempos ni fuerza una cobertura que la selección aleatoria no consiguió.
4. **Buscar con comparaciones repetidas.** Ejecuta cada N sobre exactamente el mismo conjunto.
   Cambia el orden con la semilla guardada. Incluye los reintentos en el tiempo y exige que las
   repeticiones previstas terminen conservando el contenido. Los intentos fallidos anteriores
   siguen en los registros; no reemplazan las ejecuciones completas requeridas.
5. **Elegir candidatos.** Toma el N con menor tiempo mediano —el valor central de sus tiempos
   ordenados— y los niveles medidos inmediatamente inferior y superior. Si las medianas son
   exactamente iguales, desempata por el menor N. Si el mejor está en un extremo y se
   configuró `--max-n`, añade un nivel y vuelve a comparar dentro del límite autorizado.
   Si ya llegó al límite, conserva lo medido y avisa que falta revisar el rango.
6. **Comprobar con el resto.** Repite la comparación de los tres candidatos con las encuestas
   reservadas. Para cada repetición compara los tiempos entre candidatos. Si los intervalos
   de esas diferencias incluyen cero, no afirma que haya un ganador claro. Si gana un extremo
   de los candidatos, aplica la misma regla de ampliación usando las encuestas reservadas.

### Cómo calcular el porcentaje de cada grupo

Con un porcentaje de búsqueda del 40 %, el programa toma aproximadamente el 40 %
de cada grupo y deja el resto para comprobar los candidatos. Multiplica el total de
encuestas por 0,40 y redondea al entero más cercano, con las mitades hacia arriba.
Después calcula la cantidad de cada grupo como: total seleccionado × encuestas del
grupo ÷ total de encuestas. Toma primero la parte entera de cada resultado y asigna
los lugares que faltan a las partes decimales mayores, con desempate por orden de
grupo. Así mantiene el total seleccionado sin redondear cada grupo por separado.

La semilla permite elegir al azar cuáles encuestas ocuparán esos lugares y repetir
la misma selección con el mismo inventario y código. Pequeñas, medianas y grandes
se refieren a los tres grupos de la lista ordenada por cantidad de preguntas y
subpreguntas; no son límites universales de tamaño. Cada grupo debe aportar al
menos una encuesta a búsqueda y otra a comprobación.

Buscar responde «¿qué N conviene entre los niveles propuestos?». Comprobar responde
«¿los candidatos conservan su ventaja al consultar otras encuestas?». Se mantiene el
mismo conjunto dentro de cada fase, pero no se comparan directamente sus segundos
entre fases porque contienen encuestas distintas. No es una partición de entrenamiento
de aprendizaje automático: USL se ajusta a pares de N y rendimiento del conjunto,
no a cada encuesta como ejemplo independiente. No hay una proporción universal exigida.
El 40 % reduce el trabajo de la búsqueda, que ensaya más niveles, y reserva variedad
para comprobar sólo tres candidatos; cambiarlo corresponde a un plan futuro.

Una repetición compara una vez todos los N de esa fase. Por ejemplo, una primera
repetición puede recorrer 12, 4, 8, 16 y otra 8, 16, 12, 4. También cambia el orden inicial
de las encuestas entre repeticiones, conservándolo para todos los N de una misma
repetición. Cambiar el orden ayuda a que un N no salga favorecido sólo por probarse
siempre primero o siempre al final. Por ejemplo, si el servidor tiene menos trabajo
al principio, el primer N podría parecer más rápido por ese motivo. Al cambiar el
orden, distintos N ocupan esa posición. No significa importar las encuestas una por una:
dentro de cada prueba, varias encuestas avanzan a la vez mediante los turnos.
La semilla reproduce ambos órdenes.

### Ejemplo de búsqueda, candidatos y ampliación

`--levels 4 8 12 16 20 24` compara seis límites: el salto de cuatro es una elección
de resolución y costo, no una exigencia de USL. Este ejemplo observa un intervalo
amplio con seis valores, en vez de medir cada entero. Se pueden indicar niveles
irregulares o más cercanos si se requiere mayor precisión.

Gunther recomienda al menos seis puntos de carga en su
[guía de uso de USL](https://www.perfdynamics.com/Manifesto/USLscalability.html#tth_sEc2.1);
este ejemplo utiliza seis N distintos. El mínimo de cuatro niveles aceptado por el
programa permite ajustar tres parámetros con más observaciones que parámetros;
no garantiza un ajuste fiable ni reemplaza esa recomendación. La campaña histórica
reunió nueve N distintos al incorporar sus ampliaciones.
No se encontró una regla USL que prescriba saltos de cuatro. NIST discute cómo
[elegir el tamaño del paso](https://www.itl.nist.gov/div898/handbook/pri/section5/pri5513.htm)
según el proceso y la incertidumbre del ajuste, en un método diferente de búsqueda.
Sirve como referencia para justificar una decisión explícita, no para atribuirle
a NIST nuestra separación entre niveles.

Con los valores predeterminados, búsqueda ejecuta **cuatro veces cada N** sobre las
60 encuestas: 6×4 = 24 ejecuciones completas del conjunto. El orden de N cambia;
no ejecuta necesariamente cuatro veces 4 y después cuatro veces 8. Cada vez que se
prueba un N se consultan las 60 encuestas: se toma el tiempo desde que comienza ese
trabajo hasta que termina la última encuesta y se valida su estructura.
Si 16 tiene la menor mediana, los candidatos son **12, 16 y 20**. Son límites N,
no encuestas. La comprobación compara **cuánto tarda cada N en consultar y validar
exactamente las mismas encuestas reservadas**: en este ejemplo, las 90 restantes.
Las procesa con cada N seis veces: 3×6 = 18 ejecuciones completas, antes de cualquier
ampliación. Además comprueba que el contenido no cambie y registra errores y el tiempo
de respuesta del listado. No busca tres nuevas encuestas ni exige repetir los tiempos del conjunto menor.

**Ampliar** significa añadir un valor de N fuera de los que ya se compararon.
Con `--max-n 32`, si gana 24 entre 4, 8, 12, 16, 20 y 24, el programa añade 28;
si después gana 28, añade 32. Utiliza la distancia entre los dos valores del
extremo: aquí, cuatro. Si el siguiente paso superara 32, prueba 32 y nunca lo supera.
Si gana el extremo inferior, procede hacia abajo sin bajar de N=1.

En cada ampliación vuelve a comparar los valores anteriores junto al nuevo, con
las mismas encuestas y repeticiones. Esto cuesta más que medir únicamente el valor
nuevo, pero permite compararlos durante la misma etapa. Las mediciones anteriores
se conservan en sus archivos y no se suman como repeticiones de la etapa nueva.
Cada ampliación tiene sus propias gráficas y análisis. Al reanudar, las etapas
completas se leen de disco y no vuelven a ejecutarse.

La regla se aplica tanto en búsqueda como en comprobación. Esta última empieza
con tres valores; si necesita ampliarse, añade otro a esos tres y repite la
comparación con las encuestas reservadas. Termina cuando el mejor queda dentro del
intervalo o cuando alcanza el límite configurado. Si gana N=32 en el límite,
`result.md` lo indica y `needsFurtherSearch` queda en `true`: no declara un máximo
interior. También se mantienen las paradas ante encuestas incompletas, contenido
cambiado o problemas detectados por el monitor del listado.

`--max-n` se decide antes de ejecutar. Si se omite, sigue funcionando el recorrido
sin ampliación automática: al ganar un extremo, guarda resultados y avisa. El
máximo configurado limita la carga de esta medición; no se aplica a la configuración
permanente del adaptador. Cambiarlo después de empezar requiere otro plan.

El programa compara un único factor: N. Mantiene el conjunto fijo durante cada fase. Las
repeticiones y su orden permiten observar variación entre ejecuciones; no garantizan que el
servidor o la red mantengan exactamente las mismas condiciones.

## Qué se puede configurar

| Opción de `prepare` | Significado |
| --- | --- |
| `--search-percent` | Porcentaje para búsqueda. Obligatorio; el resto comprueba. |
| `--levels` | Valores iniciales de N. Obligatorios, positivos y distintos. |
| `--max-n` | Activa la ampliación automática y fija su máximo. Debe ser al menos el mayor nivel inicial. Omitirlo mantiene el aviso sin ampliar. |
| `--rounds` | Repeticiones por N en búsqueda; cuatro por defecto. |
| `--confirmation-rounds` | Repeticiones por candidato en comprobación; seis por defecto. |
| `--seed` | Número que reproduce la selección y el orden; 20260921 por defecto. |
| `--inventory-limit` | N usado al revisar el inventario; cuatro por defecto. |
| `--survey-timeout` | Segundos máximos por encuesta, incluida la espera por turno; 120 por defecto. |

Estos valores aparecen en el plan. La ampliación sigue la regla fijada allí y conserva cada etapa por separado. Con 150–200 encuestas,
revise el tiempo máximo antes de empezar: la espera por turno puede crecer. Agotar ese tiempo
no demuestra por sí solo que LimeSurvey esté saturado.

El **tiempo máximo por encuesta** incluye sus consultas y la espera por turnos hasta
completar la estructura. El **tiempo máximo de lectura de una solicitud remota** limita
la espera de datos de una sola comunicación con LimeSurvey; no suma todas las consultas.
Por defecto son 120 y 30 segundos, respectivamente. Por ejemplo, muchas consultas breves
pueden agotar los 120 segundos de la encuesta aunque ninguna agote sus 30 segundos de
lectura. Abrir la conexión tiene otro límite, de 5 segundos. El límite de lectura se
configura como `LS_REMOTE_READ_TIMEOUT_SECONDS` en el entorno del adaptador.

## Qué resultados entrega y cómo leerlos

| Archivo o carpeta | Contenido y uso |
| --- | --- |
| `plan.md` y `plan.json` | Qué se decidió ejecutar: proporción, encuestas, N, orden reproducible y repeticiones. |
| `search.json` | Tiempos, consultas, errores y comprobaciones de contenido durante la búsqueda. |
| `candidates.json` | Candidatos elegidos o indicación de que falta ampliar el rango. |
| `confirmation.json` | Mediciones repetidas con las encuestas reservadas. |
| `result.md` y `result.json` | Menor tiempo mediano, si la ventaja quedó confirmada y si falta ampliar la comparación. |
| `analysis-search` y `analysis-confirmation` | Cálculos, comparaciones y gráficas iniciales. |
| Archivos y carpetas con `-extension-1`, `-extension-2`, etc. | Mediciones y análisis de cada ampliación, sin sobrescribir las etapas anteriores. |

**Gráfica de tiempos.** Cada punto es una ejecución completa del conjunto; la línea une
las medianas para cada N. Más abajo significa menos tiempo. Si los puntos de dos N se mezclan,
una diferencia pequeña entre sus medianas no basta para afirmar una mejora consistente.

**Curva USL.** La Ley Universal de Escalabilidad es un modelo que relaciona N con
el rendimiento, aquí medido como consultas útiles completadas por segundo. Se utiliza
la [formulación de tres parámetros de Gunther](https://perfdynamics.blogspot.com/2018/05/usl-scalability-modeling-with-three.html). Se calcula a
partir de los tiempos medidos; los reintentos añaden tiempo, pero no trabajo útil. La curva
ayuda a interpretar dónde deja de mejorar el rendimiento. Su máximo es una estimación y no
sustituye la comprobación. Los candidatos se eligen por tiempos observados. Con muy pocos
niveles o un ajuste que no se pueda calcular, la ausencia de curva queda registrada.

**Residuos.** Son la diferencia entre rendimiento medido y predicho por USL. Estar cerca de
cero indica que la predicción coincide con la medición, no que ese N sea el más rápido.

### Fórmula aplicada y ajuste

La formulación de tres parámetros utilizada es:

$$
X(N)=\frac{\gamma N}{1+\alpha(N-1)+\beta N(N-1)}
$$

N es el límite de consultas simultáneas y X(N), el rendimiento estimado. γ establece
la escala inicial; α y β representan en el modelo los costos de competir por recursos
y de las interacciones. Sus valores se estiman con las mediciones, sin identificar por sí
solos qué componente causa una demora.

El trabajo útil de una ejecución es el número de consultas necesarias para completar y
validar las mismas encuestas. Dividirlo entre su duración produce el rendimiento. Los
reintentos añaden tiempo, sin aumentar ese trabajo útil. SciPy ajusta la curva mediante
mínimos cuadrados no lineales sobre las medias de cada N, con igual peso entre niveles,
γ positivo y α y β no negativos. No se fuerza que exista un máximo finito.

Cuando β es positivo y α menor que uno, el máximo continuo es:

$$
N^*=\sqrt{\frac{1-\alpha}{\beta}}
$$

Se comprueba que quede en el intervalo medido y en N≥1. Es una predicción para contrastar,
no una configuración que deba aplicarse redondeando el resultado.

En la campaña de septiembre, las doce encuestas requirieron 2 027 consultas útiles y las
diecinueve de confirmación, 2 482. El ajuste dio γ=16,2633, α=0,09362 y β=0,003021,
R²=0,9819 y N*=17,322. Mil remuestreos de bloques completos dieron un intervalo aproximado
de 16,903 a 17,834. Se conservan juntos los niveles de cada repetición y no se hacen
nuevas consultas para ese cálculo. El intervalo depende de esos datos y del modelo;
no representa variación entre instalaciones.

La confirmación de 8, 16 y 24 sobre diecinueve encuestas apoyó 16 frente a 8: la mediana
del ahorro dentro de cada repetición fue 6,669 s, con intervalo aproximado del 95 % de
5,580 a 7,596 s. La diferencia entre 24 y 16 no distinguió una ventaja consistente;
el listado del servidor tardó más con 24. La comparación posterior frente al método
anterior cambió tanto el reparto como el máximo total y se analizó por separado.

Las gráficas, datos, cálculo y protocolo están en `.artifacts/round-robin-20260921` y
`.artifacts/round-robin-confirmation-pairs-20260921` de **JJKid/form-builder**. La redacción
completa retirada del manuscrito está preservada en `report-before.zip`, identificada
por `report-manifest.json` dentro de `.artifacts/documentation-archive-2026-10-08` del
mismo repositorio. Los coeficientes y tiempos corresponden a esa campaña; esta revisión
documental no realizó otra medición del servidor institucional.

**Intervalos de las diferencias de tiempo.** El análisis vuelve a calcular las diferencias
seleccionando al azar repeticiones completas entre los registros guardados, permitiendo
que se repitan y usando una semilla fija. Este cálculo se llama remuestreo y no
realiza nuevas consultas a LimeSurvey. Si el intervalo incluye cero, los datos
no distinguen una ventaja clara. Un intervalo que no incluye cero apoya una diferencia en estas
condiciones; no demuestra un óptimo universal. No se cuentan las consultas individuales como
si fueran repeticiones independientes de todo el conjunto.

**Tiempo del listado de LimeSurvey.** El programa mide cien solicitudes previas del listado mediante la API y
sigue midiéndolo durante la carga. El percentil 95 es el tiempo dentro del que terminó el 95 %
de esas consultas. Su aumento permite observar el costo de importar sobre esa operación.
No representa todas las acciones de otros usuarios. El monitor pausa si el listado no responde
correctamente o si sus cinco últimas solicitudes tardan más que la más lenta de la referencia
previa. Es una regla de parada explícita del programa, no un requisito de NIST ni una
certificación de ausencia de impacto en producción.

Una vez completado el plan, el mismo comando lee las etapas guardadas y regenera
el análisis y las gráficas **sin consultar LimeSurvey**:

```bash
python scripts/calibration.py run ./medicion/plan.json
```

Los **archivos de evaluación** son estos registros, cálculos y gráficas. Los JSON
permiten auditar y recalcular; los Markdown permiten leer los resultados; las gráficas
los presentan. No son nuevos documentos que mantener a mano ni contienen respuestas
de participantes. Conservar el plan, inventario y mediciones originales para reproducir
el análisis; las gráficas se pueden regenerar con el comando anterior. El análisis usa
NumPy para los cálculos, SciPy para ajustar USL y Matplotlib para las figuras.

## Configurar el resultado y cuándo repetir

El resultado distingue el menor tiempo observado de una ventaja confirmada. También
muestra si el listado de encuestas respondió más lento durante la importación.
Elegir el N más rápido exige considerar ese efecto: terminar antes las importaciones
puede hacer esperar más a quien está usando otra operación de LimeSurvey. En este
proyecto no se ha fijado con la institución un tiempo máximo aceptable para esa espera;
el programa informa lo observado y no lo presenta como un acuerdo existente.
Por eso la medición y la aplicación del resultado son acciones separadas. `run`
ya automatiza la búsqueda, la elección de tres valores, su comprobación, el análisis
y las gráficas. Al terminar restaura el límite previo; no escribe el N ganador en `.env`. Durante la medición el límite temporal de Redis afecta a las cuentas que
comparten ese destino; programarla en una ventana acordada.

Para **mostrar el N configurado en el adaptador que está ejecutándose**, ejecute desde
la raíz de Form Builder, con el servicio iniciado:

```bash
docker compose exec -T limesurvey-fastapi python -c 'from core.config import LS_SERVER_MAX_CONCURRENT_CALLS; print(LS_SERVER_MAX_CONCURRENT_CALLS)'
```

El comando muestra únicamente ese número; no cambia la configuración ni inicia mediciones.
Lee la configuración del contenedor en ejecución. Cambiar `.env` sin recrear el servicio
no actualiza ese contenedor. En el despliegue independiente del diccionario, ejecute el
comando desde su carpeta y sustituya `limesurvey-fastapi` por `limesurvey-rc2-api`.

En el despliegue completo, `LS_SERVER_MAX_CONCURRENT_CALLS` se configura en `.env`;
si falta, Compose usa 8 (o la variable anterior, por compatibilidad). Aplicar resultado es actualmente una acción manual, no un botón:
revisar `result.md`, el tiempo del listado antes y durante la carga y los errores.
`result.json` identifica el N de menor mediana (`fastestObservedN`), si su ventaja
quedó confirmada (`advantageConfirmed`) y si falta ampliar (`needsFurtherSearch`).
Un valor de menor tiempo no basta por sí solo para declararlo adecuado para el servidor.
Para adoptar un resultado aceptado, editar **esa sola variable** y ejecutar desde la raíz del ecosistema:

```bash
docker compose up -d --wait limesurvey-fastapi
```

En el despliegue independiente del diccionario, editar su `.env` y recrear
`limesurvey-rc2-api`. Mantener el mismo N en todas las réplicas. La configuración dura
hasta que se cambie: no se recalcula al iniciar sesión ni en cada importación.
No existe una opción de la interfaz que dispare esta búsqueda.

Repetir cuando cambien de forma relevante el servidor, la versión o configuración de
LimeSurvey, la red, el adaptador, el tamaño/tipo de encuestas o la carga habitual, o
cuando los tiempos observados empeoren. Es una aplicación al proyecto de la explicación
de [Google SRE sobre el costo variable de las consultas](https://sre.google/sre-book/handling-overload/);
no una periodicidad obligatoria fijada por el libro. Registrar el N adoptado junto con
las condiciones de la medición.

Como referencia de costo, la campaña histórica sobre 31 encuestas acumuló aproximadamente
46 minutos entre búsqueda, ampliaciones y comprobación, con 70 ejecuciones de conjuntos:
5 niveles × 4 repeticiones + 4 × 4 + 4 × 4 + 3 × 6 = 20 + 16 + 16 + 18.
Las primeras 52 consultaron las 12 encuestas de búsqueda; las últimas 18, las 19 de
comprobación. No son 70 ejecuciones sólo de búsqueda. El inventario previo consulta
y valida las encuestas para contar preguntas, conocer tipos y separar las procesables;
es trabajo adicional antes de comparar N.
No es el tiempo de importar una vez las 31 encuestas. Tampoco incluye el inventario,
las pausas ni dos pruebas adicionales: comparar seis veces el método de tres límites
(4,3,8) con round robin N=16 sobre las mismas diecinueve encuestas, y comparar dos
veces N=24 con N=32. La primera revisó la mejora frente al método anterior; la segunda
exploró si aumentar de 24 a 32 ayudaba. No forman parte del ajuste USL. Para 150 encuestas de complejidad
similar, reservar inicialmente dos a tres horas; es una estimación, no una medición de
ese servidor. El tamaño de las preguntas, la red y los reintentos pueden cambiarla.

## En qué se apoya y qué se conserva

Agrupar por tamaño y seleccionar dentro de cada grupo adapta el
[muestreo estratificado](https://www150.statcan.gc.ca/n1/edu/power-pouvoir/ch13/prob/5214899-eng.htm):
ambos conjuntos incluyen distintas cargas de trabajo. La
[asignación proporcional](https://www150.statcan.gc.ca/n1/pub/12-001-x/2017001/article/14817/03-eng.htm)
reparte la selección según cuántas encuestas contiene cada grupo. No se pondera la selección
para favorecer una encuesta individual por tener más preguntas.

Los [bloques aleatorizados de NIST](https://www.itl.nist.gov/div898/handbook/pri/section3/pri332.htm)
se adaptan haciendo que cada repetición compare todos los N con las mismas encuestas y
cambiando su orden. Las [ejecuciones de confirmación](https://www.itl.nist.gov/div898/handbook/pri/section4/pri46.htm)
respaldan volver a medir los candidatos. Además se utiliza otro conjunto para comprobar
si su comportamiento se conserva con otras encuestas. Tres grupos, el porcentaje y la
cantidad de repeticiones concretan estas ideas en el plan; no son cifras prescritas por
las fuentes ni una garantía de precisión sobre todas las instalaciones.

La [USL de Gunther](https://arxiv.org/abs/0808.1431) aporta el modelo de rendimiento. El
[reparto round robin](https://www.rfc-editor.org/rfc/rfc7806.html#section-2.2.2) organiza los turnos.
El resultado corresponde a consultar, convertir y validar encuestas en el adaptador: no mide
el recorrido completo del navegador, el guardado ni la publicación.

El código nuevo coordina los scripts existentes de inventario, selección, medición y análisis.
La campaña original permanece en `.artifacts/round-robin-20260921`, en el repositorio principal:
su selección de doce encuestas para buscar y diecinueve para comprobar fue deliberada
por cobertura y no se reetiqueta como aleatoria. En esa campaña se amplió el rango
manualmente; `--max-n` automatiza ese paso para nuevas ejecuciones. La extensión
`.artifacts/round-robin-confirmation-pairs-20260921` conserva la comparación con el método
anterior y su cambio de regla del monitor. Esos archivos incluyen sus propios README y no
se modifican para adaptarlos a esta guía. Los archivos locales de medición deben transferirse junto con
el código si se quiere reproducir aquella campaña; no aparecen automáticamente al clonar.
