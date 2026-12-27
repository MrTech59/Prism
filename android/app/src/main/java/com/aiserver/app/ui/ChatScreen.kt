package com.aiserver.app.ui

import android.Manifest
import android.net.Uri
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.core.*
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.automirrored.filled.Send
import androidx.compose.material.icons.automirrored.filled.VolumeUp
import androidx.compose.material.icons.filled.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil.compose.AsyncImage
import com.aiserver.app.data.Api
import com.aiserver.app.data.AttachmentMeta
import com.aiserver.app.data.Message
import com.aiserver.app.data.ModelsResponse
import com.aiserver.app.data.UploadOut
import com.aiserver.app.data.VoicesResponse
import com.aiserver.app.voice.AudioRecorder
import com.aiserver.app.voice.TtsPlayer
import com.aiserver.app.voice.VoiceSession
import kotlinx.coroutines.launch

private val BubbleUser = Color(0xFF2F2F2F)
private val BubbleAi = Color(0xFF2F2F2F)
private val Muted = Color(0xFF8E8E8E)

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ChatScreen(conversationId: Int, onBack: () -> Unit, onOpenLibrary: () -> Unit) {
    val vm = chatViewModel(conversationId)
    val messages by vm.messages.collectAsState()
    val liveReasoning by vm.liveReasoning.collectAsState()
    val liveContent by vm.liveContent.collectAsState()
    val streaming by vm.streaming.collectAsState()
    val error by vm.error.collectAsState()

    var text by remember { mutableStateOf("") }
    var pending by remember { mutableStateOf<List<UploadOut>>(emptyList()) }
    var models by remember { mutableStateOf<ModelsResponse?>(null) }
    var voices by remember { mutableStateOf<VoicesResponse?>(null) }
    var selectedModel by remember { mutableStateOf<String?>(null) }
    var selectedVoice by remember { mutableStateOf<String?>(null) }
    var autoSpeak by remember { mutableStateOf(false) }
    var showSettings by remember { mutableStateOf(false) }
    var micState by remember { mutableStateOf<AudioRecorder?>(null) }
    var recording by remember { mutableStateOf(false) }
    var editing by remember { mutableStateOf<Message?>(null) }
    var editText by remember { mutableStateOf("") }
    var showCamera by remember { mutableStateOf(false) }
    var attachMenu by remember { mutableStateOf(false) }
    var voiceMode by remember { mutableStateOf(false) }
    var voiceSession by remember { mutableStateOf<VoiceSession?>(null) }

    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val listState = rememberLazyListState()

    LaunchedEffect(Unit) {
        try { models = Api.listModels() } catch (_: Exception) {}
        try { voices = Api.listVoices() } catch (_: Exception) {}
        selectedModel = models?.default
        selectedVoice = voices?.default?.substringAfterLast('/')?.removeSuffix(".onnx")
    }

    // Share-to-Prism: send any text shared into the app as the first message.
    LaunchedEffect(Unit) {
        val shared = com.aiserver.app.data.ShareBus.pending
        if (!shared.isNullOrBlank()) {
            com.aiserver.app.data.ShareBus.pending = null
            vm.send(shared, emptyList(), null)
        }
    }

    // Auto-speak: enqueue sentences as they stream (always on in voice mode)
    var spokenUpTo by remember { mutableStateOf(0) }
    LaunchedEffect(liveContent, autoSpeak, voiceMode) {
        if (!autoSpeak && !voiceMode) return@LaunchedEffect
        val ready = extractSentences(liveContent, spokenUpTo)
        for (s in ready.first) TtsPlayer.enqueue(s, selectedVoice)
        spokenUpTo = ready.second
    }
    LaunchedEffect(streaming) {
        if (!streaming) {
            if ((autoSpeak || voiceMode) && liveContent.isNotEmpty()) {
                TtsPlayer.enqueue(liveContent.substring(spokenUpTo), selectedVoice)
            }
            spokenUpTo = 0
        }
    }

    // Attachment picked from the full-screen library
    LaunchedEffect(Unit) {
        com.aiserver.app.data.AttachmentBus.picked.collect { up ->
            if (up != null) {
                pending = pending + up
                com.aiserver.app.data.AttachmentBus.picked.value = null
            }
        }
    }

    // Scroll to bottom on new content
    LaunchedEffect(messages.size, liveContent.length) {
        val last = (messages.size - 1).coerceAtLeast(0)
        if (messages.isNotEmpty() || liveContent.isNotEmpty()) {
            listState.animateScrollToItem(last + if (streaming) 1 else 0)
        }
    }

    val micPermission = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted) {
            val rec = AudioRecorder()
            rec.start()
            micState = rec
            recording = true
        }
    }

    val cameraPermission = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted -> if (granted) showCamera = true }

    fun handleUtterance(wav: ByteArray) {
        scope.launch {
            try {
                val t = Api.transcribe(wav, "speech.wav").trim()
                if (t.isEmpty() || !voiceMode) return@launch
                // Wait for any in-flight reply before sending
                var waited = 0
                while (streaming && waited < 300) {
                    kotlinx.coroutines.delay(300)
                    waited++
                }
                if (!voiceMode) return@launch
                vm.send(t, emptyList(), selectedModel)
            } catch (_: Exception) { }
        }
    }

    fun startVoice() {
        val session = VoiceSession(
            isTtsActive = { TtsPlayer.isBusy() },
            onUtterance = { wav -> handleUtterance(wav) },
            onBargeIn = {
                TtsPlayer.interrupt()
                Api.cancelStream()
            },
        )
        session.start()
        voiceSession = session
        voiceMode = true
    }

    fun stopVoice() {
        voiceMode = false
        voiceSession?.stop()
        voiceSession = null
        TtsPlayer.interrupt()
    }

    val voicePermission = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted -> if (granted) startVoice() }

    DisposableEffect(Unit) {
        onDispose { voiceSession?.stop() }
    }

    fun pickFiles(uris: List<Uri>, isImage: Boolean) {
        scope.launch {
            for (uri in uris) {
                try {
                    val name = uri.lastPathSegment ?: "file"
                    val mime = context.contentResolver.getType(uri) ?: "application/octet-stream"
                    if (isImage && !mime.startsWith("image/")) continue
                    val bytes = context.contentResolver.openInputStream(uri)?.use { it.readBytes() }
                        ?: continue
                    val up = Api.upload(bytes, name, mime)
                    pending = pending + up
                } catch (_: Exception) { }
            }
        }
    }

    val imagePicker = rememberLauncherForActivityResult(
        ActivityResultContracts.GetMultipleContents()
    ) { uris -> pickFiles(uris, isImage = true) }

    val docPicker = rememberLauncherForActivityResult(
        ActivityResultContracts.OpenMultipleDocuments()
    ) { uris -> pickFiles(uris, isImage = false) }

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text("Chat", maxLines = 1) },
                navigationIcon = {
                    IconButton(onClick = onBack) { Icon(Icons.AutoMirrored.Filled.ArrowBack, "Back") }
                },
                actions = {
                    IconButton(onClick = { showSettings = true }) {
                        Icon(Icons.Default.Tune, "Chat settings")
                    }
                },
            )
        },
        bottomBar = {
            Surface(tonalElevation = 2.dp) {
                Column {
                    if (pending.isNotEmpty()) {
                        Row(
                            Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()).padding(horizontal = 8.dp, vertical = 4.dp),
                            horizontalArrangement = Arrangement.spacedBy(6.dp),
                        ) {
                            pending.forEach { up ->
                                AssistChip(
                                    onClick = { pending = pending - up },
                                    label = { Text(up.filename.take(20), fontSize = 11.sp) },
                                    leadingIcon = {
                                        if (up.mime.startsWith("image/")) {
                                            AsyncImage(model = Api.fileUrl(up.url), contentDescription = null, modifier = Modifier.size(20.dp).clip(CircleShape))
                                        }
                                    },
                                )
                            }
                        }
                    }
                    Row(
                        Modifier.fillMaxWidth().padding(horizontal = 8.dp, vertical = 6.dp),
                        verticalAlignment = Alignment.Bottom,
                    ) {
                        Box {
                            IconButton(onClick = { attachMenu = true }) {
                                Icon(Icons.Default.AttachFile, "Attach")
                            }
                            DropdownMenu(
                                expanded = attachMenu,
                                onDismissRequest = { attachMenu = false },
                            ) {
                                DropdownMenuItem(
                                    text = { Text("Camera (look mode)") },
                                    leadingIcon = { Icon(Icons.Default.PhotoCamera, null) },
                                    onClick = {
                                        attachMenu = false
                                        cameraPermission.launch(Manifest.permission.CAMERA)
                                    },
                                )
                                DropdownMenuItem(
                                    text = { Text("Photos") },
                                    leadingIcon = { Icon(Icons.Default.Image, null) },
                                    onClick = {
                                        attachMenu = false
                                        imagePicker.launch("image/*")
                                    },
                                )
                                DropdownMenuItem(
                                    text = { Text("Documents") },
                                    leadingIcon = { Icon(Icons.Default.Description, null) },
                                    onClick = {
                                        attachMenu = false
                                        docPicker.launch(arrayOf("*/*"))
                                    },
                                )
                                DropdownMenuItem(
                                    text = { Text("Library") },
                                    leadingIcon = { Icon(Icons.Default.Folder, null) },
                                    onClick = {
                                        attachMenu = false
                                        onOpenLibrary()
                                    },
                                )
                            }
                        }
                        OutlinedTextField(
                            value = text,
                            onValueChange = { text = it },
                            modifier = Modifier.weight(1f),
                            placeholder = { Text("Message…") },
                            maxLines = 4,
                            keyboardOptions = KeyboardOptions(imeAction = ImeAction.Send),
                        )
                        // Voice conversation toggle
                        IconButton(
                            onClick = {
                                if (voiceMode) stopVoice() else voicePermission.launch(Manifest.permission.RECORD_AUDIO)
                            },
                        ) {
                            Icon(
                                Icons.Default.Call,
                                "Voice conversation",
                                tint = if (voiceMode) Color(0xFF10A37F) else MaterialTheme.colorScheme.onSurface,
                            )
                        }
                        // Mic
                        IconButton(
                            enabled = !voiceMode,
                            onClick = {
                            if (recording) {
                                val wav = micState?.stop()
                                recording = false
                                micState = null
                                if (wav != null) {
                                    scope.launch {
                                        try {
                                            val t = Api.transcribe(wav, "speech.wav")
                                            if (t.isNotBlank()) text = if (text.isBlank()) t else "$text $t"
                                        } catch (_: Exception) { }
                                    }
                                }
                            } else {
                                micPermission.launch(Manifest.permission.RECORD_AUDIO)
                            }
                        }) {
                            Icon(
                                if (recording) Icons.Default.FiberManualRecord else Icons.Default.Mic,
                                "Mic",
                                tint = if (recording) Color(0xFFC0392B) else MaterialTheme.colorScheme.onSurface,
                            )
                        }
                        if (streaming) {
                            IconButton(onClick = { vm.stop() }) {
                                Icon(Icons.Default.Close, "Stop", tint = Color(0xFFC0392B))
                            }
                        }
                        IconButton(
                            enabled = !streaming && (text.isNotBlank() || pending.isNotEmpty()),
                            onClick = {
                                val msg = text.trim()
                                val ids = pending.map { it.id }
                                text = ""
                                pending = emptyList()
                                vm.send(msg, ids, selectedModel)
                            },
                        ) {
                            Icon(
                                Icons.AutoMirrored.Filled.Send,
                                "Send",
                                tint = MaterialTheme.colorScheme.primary,
                            )
                        }
                    }
                }
            }
        },
    ) { padding ->
        LazyColumn(
            state = listState,
            modifier = Modifier.fillMaxSize().padding(padding),
            contentPadding = PaddingValues(vertical = 8.dp),
        ) {
            itemsIndexed(messages, key = { _, m -> m.id }) { index, m ->
                val isLast = index == messages.lastIndex
                MessageBubble(
                    m,
                    selectedVoice,
                    modifier = Modifier.animateItem(),
                    onEdit = if (!streaming && m.role == "user") {
                        { editing = m; editText = m.content }
                    } else null,
                    onRegenerate = if (!streaming && isLast && m.role == "assistant") {
                        { vm.regenerate(selectedModel) }
                    } else null,
                )
                HorizontalDivider(color = Color(0xFF2A2A2A))
            }
            if (streaming || liveContent.isNotEmpty() || liveReasoning.isNotEmpty()) {
                item {
                    StreamingBubble(liveReasoning, liveContent)
                }
            }
            error?.let {
                item {
                    Text(
                        "Error: $it",
                        color = MaterialTheme.colorScheme.error,
                        modifier = Modifier.padding(12.dp),
                    )
                }
            }
        }
    }

    if (showSettings) {
        ChatSettingsDialog(
            models = models,
            voices = voices,
            selectedModel = selectedModel,
            selectedVoice = selectedVoice,
            autoSpeak = autoSpeak,
            onModel = { selectedModel = it },
            onVoice = { selectedVoice = it },
            onAutoSpeak = { autoSpeak = it },
            onDismiss = { showSettings = false },
        )
    }

    if (showCamera) {
        LookModeDialog(
            onAttach = { frames ->
                pending = (pending + frames).distinctBy { it.id }
                showCamera = false
            },
            onAsk = { q, frame ->
                vm.send(q, listOf(frame.id), selectedModel)
                showCamera = false
            },
            onDismiss = { showCamera = false },
        )
    }

    editing?.let { m ->
        AlertDialog(
            onDismissRequest = { editing = null },
            title = { Text("Edit message") },
            text = {
                OutlinedTextField(
                    value = editText,
                    onValueChange = { editText = it },
                    modifier = Modifier.fillMaxWidth(),
                    maxLines = 6,
                )
            },
            confirmButton = {
                TextButton(onClick = {
                    val t = editText.trim()
                    if (t.isNotEmpty()) vm.editMessage(m.id, t, selectedModel)
                    editing = null
                }) { Text("Send") }
            },
            dismissButton = {
                TextButton(onClick = { editing = null }) { Text("Cancel") }
            },
        )
    }
}

@Composable
fun MessageBubble(
    m: Message,
    voice: String?,
    modifier: Modifier = Modifier,
    onEdit: (() -> Unit)? = null,
    onRegenerate: (() -> Unit)? = null,
) {
    val isUser = m.role == "user"
    Row(
        modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 8.dp),
        horizontalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        Box(
            Modifier.size(28.dp).clip(CircleShape).background(
                if (isUser) Color(0xFF5436DA) else Color(0xFF10A37F)
            ),
            contentAlignment = Alignment.Center,
        ) {
            Icon(
                if (isUser) Icons.Default.Person else Icons.Default.AutoAwesome,
                contentDescription = null,
                tint = Color.White,
                modifier = Modifier.size(16.dp),
            )
        }
        Column(Modifier.weight(1f)) {
            if (m.attachments.isNotEmpty()) {
                Row(horizontalArrangement = Arrangement.spacedBy(6.dp), modifier = Modifier.padding(bottom = 4.dp)) {
                    m.attachments.forEach { a -> AttachmentChip(a) }
                }
            }
            if (isUser) {
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(4.dp),
                    modifier = Modifier.align(Alignment.End),
                ) {
                    onEdit?.let {
                        IconButton(onClick = it, modifier = Modifier.size(28.dp)) {
                            Icon(Icons.Default.Edit, "Edit", tint = Muted, modifier = Modifier.size(16.dp))
                        }
                    }
                    Surface(
                        color = BubbleUser,
                        shape = RoundedCornerShape(16.dp),
                    ) {
                        Text(
                            m.content,
                            color = Color(0xFFECECEC),
                            fontSize = 15.sp,
                            modifier = Modifier.padding(horizontal = 12.dp, vertical = 8.dp),
                        )
                    }
                }
            } else {
                MarkdownText(m.content)
                Row {
                    IconButton(onClick = { TtsPlayer.enqueue(m.content, voice) }, modifier = Modifier.size(32.dp)) {
                        Icon(Icons.AutoMirrored.Filled.VolumeUp, "Listen", tint = Muted, modifier = Modifier.size(18.dp))
                    }
                    onRegenerate?.let {
                        TextButton(onClick = it, contentPadding = PaddingValues(horizontal = 8.dp)) {
                            Icon(Icons.Default.Refresh, null, tint = Muted, modifier = Modifier.size(14.dp))
                            Spacer(Modifier.width(4.dp))
                            Text("Regenerate", fontSize = 12.sp, color = Muted)
                        }
                    }
                }
            }
        }
    }
}

@Composable
fun StreamingBubble(reasoning: String, content: String) {
    val pulse = rememberInfiniteTransition(label = "streamPulse")
    val avatarAlpha by pulse.animateFloat(
        initialValue = 0.55f,
        targetValue = 1f,
        animationSpec = infiniteRepeatable(tween(900), RepeatMode.Reverse),
        label = "avatarAlpha",
    )
    val caretPhase by pulse.animateFloat(
        initialValue = 0f,
        targetValue = 1f,
        animationSpec = infiniteRepeatable(tween(530), RepeatMode.Reverse),
        label = "caretPhase",
    )
    val caret = if (caretPhase < 0.5f) " ▍" else "  "
    Row(
        Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 8.dp),
        horizontalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        Box(
            Modifier.size(28.dp).clip(CircleShape).background(Color(0xFF10A37F)).alpha(avatarAlpha),
            contentAlignment = Alignment.Center,
        ) {
            Icon(Icons.Default.AutoAwesome, null, tint = Color.White, modifier = Modifier.size(16.dp))
        }
        Column(Modifier.weight(1f)) {
            if (reasoning.isNotEmpty()) {
                Text(
                    reasoning.take(600),
                    color = Muted,
                    fontSize = 12.sp,
                    maxLines = 4,
                )
            }
            if (content.isEmpty() && reasoning.isEmpty()) {
                Text("Thinking…$caret", color = Muted)
            } else {
                MarkdownText((content.ifEmpty { "…" }) + caret)
            }
        }
    }
}

@Composable
fun AttachmentChip(a: AttachmentMeta) {
    if (a.mime.startsWith("image/")) {
        AsyncImage(
            model = Api.fileUrl(a.url),
            contentDescription = a.filename,
            modifier = Modifier.size(64.dp).clip(RoundedCornerShape(8.dp)),
        )
    } else {
        Surface(shape = RoundedCornerShape(8.dp), color = Color(0xFF2A2A2A)) {
            Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.padding(horizontal = 8.dp, vertical = 6.dp)) {
                Icon(Icons.Default.Description, null, tint = Muted, modifier = Modifier.size(14.dp))
                Spacer(Modifier.width(4.dp))
                Text(a.filename.take(24), fontSize = 11.sp)
            }
        }
    }
}

@Composable
fun ChatSettingsDialog(
    models: ModelsResponse?,
    voices: VoicesResponse?,
    selectedModel: String?,
    selectedVoice: String?,
    autoSpeak: Boolean,
    onModel: (String) -> Unit,
    onVoice: (String) -> Unit,
    onAutoSpeak: (Boolean) -> Unit,
    onDismiss: () -> Unit,
) {
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text("Chat settings") },
        text = {
            Column(Modifier.verticalScroll(rememberScrollState())) {
                Text("Model", style = MaterialTheme.typography.labelLarge)
                models?.models?.forEach { m ->
                    Row(
                        Modifier.fillMaxWidth().clickable { onModel(m.id) },
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        RadioButton(selected = selectedModel == m.id, onClick = { onModel(m.id) })
                        Text("${m.role}: ${m.id}", fontSize = 13.sp)
                    }
                }
                Spacer(Modifier.height(8.dp))
                Text("Voice", style = MaterialTheme.typography.labelLarge)
                voices?.voices?.forEach { v ->
                    val name = v.substringAfterLast('/').removeSuffix(".onnx")
                    Row(
                        Modifier.fillMaxWidth().clickable { onVoice(v) },
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        RadioButton(selected = selectedVoice == v, onClick = { onVoice(v) })
                        Text(name, fontSize = 13.sp)
                    }
                }
                Spacer(Modifier.height(8.dp))
                Row(
                    Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Text("Auto-speak replies", fontSize = 13.sp)
                    Switch(checked = autoSpeak, onCheckedChange = onAutoSpeak)
                }
            }
        },
        confirmButton = { TextButton(onClick = onDismiss) { Text("Done") } },
    )
}

private fun extractSentences(text: String, from: Int): Pair<List<String>, Int> {
    val out = mutableListOf<String>()
    val re = Regex("[^.!?\\n]+[.!?]+(?=\\s|$)")
    var next = from
    for (m in re.findAll(text)) {
        if (m.range.first < from) continue
        out.add(m.value)
        next = m.range.last + 1
    }
    return out to next
}
