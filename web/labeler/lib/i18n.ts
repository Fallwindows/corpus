export type Lang = "en" | "es";

const en = {
  appName: "Corpus",
  tagline: "Label photos and video. Get paid for approved work.",
  loading: "Loading…",
  // demo sign-in (Vercel preview only)
  demoSignInTitle: "Sign in to the demo",
  demoSignInNote: "Demo account: username test, password test. Demo data only; nothing here is real.",
  username: "Username",
  password: "Password",
  badCredentials: "Wrong username or password.",
  signInFailed: "Could not sign in. Check your connection and try again.",
  otherTestWorkers: "Other test workers (sign in above first)",
  // sign-in
  devOnly: "DEV ONLY",
  devSignInTitle: "Development sign-in",
  devSignInNote:
    "This screen exists only for local development. Real sign-in is not built yet. Your worker ID is sent as the X-Worker-Id header.",
  workerId: "Worker ID",
  workerIdHelp: "A UUID, for example 22222222-2222-4222-8222-222222222222",
  invalidUuid: "That is not a valid UUID.",
  generate: "Generate a new ID",
  signIn: "Sign in",
  signOut: "Sign out",
  projectId: "Project ID",
  seededWorkers: "Workers seeded in the dev fake API",
  // home
  hello: "Your status",
  startLabeling: "Start labeling",
  startReviewing: "Review labels",
  refresh: "Refresh",
  couldNotLoadStatus: "We could not load your status.",
  tryAgain: "Try again",
  status_trial: "Trial",
  status_trial_failed: "Trial not passed",
  status_standard: "Labeler",
  status_probation: "Probation",
  status_flagged: "Flagged",
  status_reviewer: "Reviewer",
  status_cut_off: "Access ended",
  explain_trial:
    "Your first {total} tasks are practice tasks with known answers. Every one must be correct to pass. Take your time — accuracy matters more than speed.",
  explain_trial_failed:
    "One of your practice tasks did not match the known answer, so the trial ended. You cannot take new tasks. Contact the team if you think this is a mistake.",
  explain_standard:
    "You can label any available task. A few of your labels are checked at random, and some are labeled by a second person to compare.",
  explain_probation:
    "One of your labels was confirmed wrong after a check. All of your past work is being re-checked, and every new label you submit will be reviewed. You can keep working.",
  explain_flagged:
    "Your past work was re-checked and was fine apart from one mistake. Your account is marked, and a check that fails again may end your access.",
  explain_reviewer:
    "You have a very low error rate, so you can also review other people's labels. You never see who made a label, and you never review your own.",
  explain_cut_off:
    "Several of your labels were confirmed wrong, so you can no longer take tasks. Your past work is being re-checked. Contact the team if you have questions.",
  trialProgress: "Practice tasks correct",
  checksPassed: "Checks passed",
  checksFailed: "Checks failed",
  // task
  task: "Task",
  timeLeft: "Time left",
  leaseWarning: "Less than a minute left. Submit soon or the task goes back to the queue.",
  leaseExpired: "Time ran out. This task went back to the queue.",
  leaseLost: "This task is no longer yours (time ran out or it was taken back). Loading the next one…",
  submit: "Submit",
  submitting: "Sending…",
  skip: "Skip",
  next: "Next task",
  back: "Home",
  noWorkTitle: "No tasks right now",
  noWorkBody: "There is nothing to label at the moment. Check back later.",
  checkAgain: "Check again",
  notAllowed: "Your account status does not allow taking this kind of task.",
  tooManyLeases: "You already hold the maximum number of tasks. Finish or wait for pending ones to sync.",
  networkError: "No connection. Check your signal and try again.",
  serverBusy: "The server is busy. Trying again…",
  genericError: "Something went wrong.",
  errorCode: "Error code",
  submitted: "Submitted. Thank you!",
  replayed: "Already received earlier — nothing was sent twice.",
  queuedOffline: "Saved on this device. It will be sent automatically when you are back online.",
  syncFailed: "A saved answer could not be delivered",
  pendingSync: "{n} waiting to sync",
  syncNow: "Sync now",
  allSynced: "All synced",
  offline: "Offline",
  // bbox
  boxes: "Boxes",
  noBoxes: "No boxes yet. Drag on the image to draw one.",
  noBoxesConfirm: "Submit with no boxes? Only do this if there is nothing to label.",
  className: "Class",
  pickClass: "Pick a class, then drag on the image to draw a box.",
  deleteBox: "Delete box",
  deleteSelected: "Delete",
  undo: "Undo",
  box: "Box",
  selected: "selected",
  shortcuts: "Keyboard: 1–9 class · Del delete · arrows move (Shift = 10px) · Esc deselect · Ctrl+Z undo · Ctrl+Enter submit",
  drawHint: "Drag to draw a box · tap a box, then a class, to change it · drag corners to resize",
  // media
  noPreview: "No preview available",
  mediaFailed: "The image did not load (weak signal?). Try again, or skip this task.",
  videoNote: "Video: frame-by-frame labeling will come in a later version. Please skip this task for now.",
  mediaProtected: "Protected content — do not copy or share.",
  // review
  reviewTitle: "Review this label",
  reviewHelp: "Check every box: right place, tight fit, correct class, nothing missed.",
  approve: "Approve",
  reject: "Reject",
  reason: "Reason",
  reasonRequired: "Please give a reason for rejecting.",
  reasonPlaceholder: "What is wrong with this label?",
  reasonWrongClass: "Wrong class",
  reasonLoose: "Box not tight",
  reasonMissed: "Missed objects",
  reasonExtra: "Extra boxes",
  noLabel: "The label could not be shown.",
  unsupportedTask: "This task type ({schema}) is not supported by this version of the app. Please skip it.",
  language: "Español",
  languageLabel: "Cambiar a español",
};

export type Messages = typeof en;
export type MsgKey = keyof Messages;

const es: Messages = {
  appName: "Corpus",
  tagline: "Etiquete fotos y videos. Reciba pago por el trabajo aprobado.",
  loading: "Cargando…",
  demoSignInTitle: "Entrar a la demostración",
  demoSignInNote: "Cuenta de prueba: usuario test, contraseña test. Solo datos de demostración; nada aquí es real.",
  username: "Usuario",
  password: "Contraseña",
  badCredentials: "Usuario o contraseña incorrectos.",
  signInFailed: "No se pudo entrar. Revise su conexión e intente de nuevo.",
  otherTestWorkers: "Otros trabajadores de prueba (entre arriba primero)",
  devOnly: "SOLO DESARROLLO",
  devSignInTitle: "Acceso de desarrollo",
  devSignInNote:
    "Esta pantalla existe solo para desarrollo local. El acceso real aún no está hecho. Su ID de trabajador se envía en el encabezado X-Worker-Id.",
  workerId: "ID de trabajador",
  workerIdHelp: "Un UUID, por ejemplo 22222222-2222-4222-8222-222222222222",
  invalidUuid: "Ese no es un UUID válido.",
  generate: "Generar un ID nuevo",
  signIn: "Entrar",
  signOut: "Salir",
  projectId: "ID de proyecto",
  seededWorkers: "Trabajadores de prueba en la API falsa",
  hello: "Su estado",
  startLabeling: "Empezar a etiquetar",
  startReviewing: "Revisar etiquetas",
  refresh: "Actualizar",
  couldNotLoadStatus: "No pudimos cargar su estado.",
  tryAgain: "Intentar de nuevo",
  status_trial: "Prueba",
  status_trial_failed: "Prueba no aprobada",
  status_standard: "Etiquetador",
  status_probation: "Período de revisión",
  status_flagged: "Marcado",
  status_reviewer: "Revisor",
  status_cut_off: "Acceso terminado",
  explain_trial:
    "Sus primeras {total} tareas son de práctica, con respuestas conocidas. Todas deben estar correctas para aprobar. Tómese su tiempo: la precisión importa más que la velocidad.",
  explain_trial_failed:
    "Una de sus tareas de práctica no coincidió con la respuesta conocida, así que la prueba terminó. No puede tomar tareas nuevas. Contacte al equipo si cree que es un error.",
  explain_standard:
    "Puede etiquetar cualquier tarea disponible. Algunas de sus etiquetas se revisan al azar, y otras las etiqueta una segunda persona para comparar.",
  explain_probation:
    "Se confirmó un error en una de sus etiquetas. Todo su trabajo anterior se está revisando de nuevo y cada etiqueta nueva será revisada. Puede seguir trabajando.",
  explain_flagged:
    "Su trabajo anterior fue revisado y estaba bien salvo un error. Su cuenta quedó marcada; si otra revisión falla, podría perder el acceso.",
  explain_reviewer:
    "Tiene muy pocos errores, así que también puede revisar etiquetas de otras personas. Nunca verá quién hizo una etiqueta ni revisará la suya.",
  explain_cut_off:
    "Se confirmaron varios errores en sus etiquetas, así que ya no puede tomar tareas. Su trabajo anterior se está revisando. Contacte al equipo si tiene preguntas.",
  trialProgress: "Tareas de práctica correctas",
  checksPassed: "Revisiones aprobadas",
  checksFailed: "Revisiones fallidas",
  task: "Tarea",
  timeLeft: "Tiempo restante",
  leaseWarning: "Queda menos de un minuto. Envíe pronto o la tarea vuelve a la fila.",
  leaseExpired: "Se acabó el tiempo. Esta tarea volvió a la fila.",
  leaseLost: "Esta tarea ya no es suya (se acabó el tiempo o fue retirada). Cargando la siguiente…",
  submit: "Enviar",
  submitting: "Enviando…",
  skip: "Saltar",
  next: "Siguiente tarea",
  back: "Inicio",
  noWorkTitle: "No hay tareas por ahora",
  noWorkBody: "No hay nada que etiquetar en este momento. Vuelva a revisar más tarde.",
  checkAgain: "Revisar de nuevo",
  notAllowed: "El estado de su cuenta no permite tomar este tipo de tarea.",
  tooManyLeases: "Ya tiene el máximo de tareas abiertas. Termine o espere a que se sincronicen las pendientes.",
  networkError: "Sin conexión. Revise su señal e intente de nuevo.",
  serverBusy: "El servidor está ocupado. Reintentando…",
  genericError: "Algo salió mal.",
  errorCode: "Código de error",
  submitted: "Enviado. ¡Gracias!",
  replayed: "Ya se había recibido; no se envió dos veces.",
  queuedOffline: "Guardado en este dispositivo. Se enviará solo cuando vuelva la conexión.",
  syncFailed: "Una respuesta guardada no se pudo entregar",
  pendingSync: "{n} por sincronizar",
  syncNow: "Sincronizar",
  allSynced: "Todo sincronizado",
  offline: "Sin conexión",
  boxes: "Cuadros",
  noBoxes: "Aún no hay cuadros. Arrastre sobre la imagen para dibujar uno.",
  noBoxesConfirm: "¿Enviar sin cuadros? Hágalo solo si no hay nada que etiquetar.",
  className: "Clase",
  pickClass: "Elija una clase y arrastre sobre la imagen para dibujar un cuadro.",
  deleteBox: "Borrar cuadro",
  deleteSelected: "Borrar",
  undo: "Deshacer",
  box: "Cuadro",
  selected: "seleccionado",
  shortcuts: "Teclado: 1–9 clase · Supr borrar · flechas mover (Mayús = 10px) · Esc quitar selección · Ctrl+Z deshacer · Ctrl+Enter enviar",
  drawHint: "Arrastre para dibujar un cuadro · toque un cuadro y luego una clase para cambiarla · arrastre las esquinas para cambiar el tamaño",
  noPreview: "Vista previa no disponible",
  mediaFailed: "La imagen no cargó (¿señal débil?). Intente de nuevo o salte esta tarea.",
  videoNote: "Video: el etiquetado cuadro por cuadro llegará en una versión futura. Por ahora salte esta tarea.",
  mediaProtected: "Contenido protegido: no lo copie ni lo comparta.",
  reviewTitle: "Revise esta etiqueta",
  reviewHelp: "Revise cada cuadro: lugar correcto, ajuste exacto, clase correcta, nada faltante.",
  approve: "Aprobar",
  reject: "Rechazar",
  reason: "Motivo",
  reasonRequired: "Indique un motivo para rechazar.",
  reasonPlaceholder: "¿Qué está mal en esta etiqueta?",
  reasonWrongClass: "Clase incorrecta",
  reasonLoose: "Cuadro no ajustado",
  reasonMissed: "Faltan objetos",
  reasonExtra: "Cuadros de más",
  noLabel: "No se pudo mostrar la etiqueta.",
  unsupportedTask: "Este tipo de tarea ({schema}) no está disponible en esta versión. Por favor sáltela.",
  language: "English",
  languageLabel: "Switch to English",
};

export const messages: Record<Lang, Messages> = { en, es };

export function detectLang(navLangs: readonly string[] | undefined): Lang {
  for (const l of navLangs ?? []) {
    const p = l.toLowerCase().slice(0, 2);
    if (p === "es") return "es";
    if (p === "en") return "en";
  }
  return "en";
}

export function format(s: string, vars?: Record<string, string | number>): string {
  if (!vars) return s;
  return s.replace(/\{(\w+)\}/g, (m, k) => (k in vars ? String(vars[k]) : m));
}

/** Display names for bbox class ids (payload keeps the English id). */
export const classNames: Record<Lang, Record<string, string>> = {
  en: { cow: "Cow", calf: "Calf", horse: "Horse", sheep: "Sheep", goat: "Goat", dog: "Dog", person: "Person", vehicle: "Vehicle", other: "Other" },
  es: { cow: "Vaca", calf: "Becerro", horse: "Caballo", sheep: "Oveja", goat: "Cabra", dog: "Perro", person: "Persona", vehicle: "Vehículo", other: "Otro" },
};
