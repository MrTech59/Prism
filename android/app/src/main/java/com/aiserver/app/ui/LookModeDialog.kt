package com.aiserver.app.ui

import android.content.Context
import androidx.camera.core.CameraSelector
import androidx.camera.core.ImageCapture
import androidx.camera.core.ImageCaptureException
import androidx.camera.core.Preview
import androidx.camera.lifecycle.ProcessCameraProvider
import androidx.camera.view.PreviewView
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Close
import androidx.compose.material.icons.filled.PhotoCamera
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import androidx.core.content.ContextCompat
import androidx.lifecycle.compose.LocalLifecycleOwner
import coil.compose.AsyncImage
import com.aiserver.app.data.Api
import com.aiserver.app.data.UploadOut
import java.io.File
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

private const val CAPTURE_INTERVAL_MS = 4000L
private const val MAX_FRAMES = 4

/**
 * "Look mode": live camera preview that auto-captures a frame every few
 * seconds, uploads each to the server, and lets the user ask the vision
 * model about the latest frame or attach the captures to a message.
 */
@Composable
fun LookModeDialog(
    onAttach: (List<UploadOut>) -> Unit,
    onAsk: (String, UploadOut) -> Unit,
    onDismiss: () -> Unit,
) {
    val context = LocalContext.current
    val lifecycleOwner = LocalLifecycleOwner.current
    val scope = rememberCoroutineScope()

    var frames by remember { mutableStateOf<List<UploadOut>>(emptyList()) }
    var capturing by remember { mutableStateOf(true) }
    var question by remember { mutableStateOf("What do you see?") }
    var cameraError by remember { mutableStateOf<String?>(null) }
    val imageCapture = remember { mutableStateOf<ImageCapture?>(null) }

    // Auto-capture loop
    LaunchedEffect(capturing) {
        while (capturing) {
            delay(CAPTURE_INTERVAL_MS)
            captureFrame(scope, context, imageCapture.value) { up ->
                if (up != null) frames = (frames + up).takeLast(MAX_FRAMES)
            }
        }
    }

    Dialog(
        onDismissRequest = onDismiss,
        properties = DialogProperties(usePlatformDefaultWidth = false),
    ) {
        Surface(
            modifier = Modifier.fillMaxSize(),
            color = Color.Black,
        ) {
            Column(Modifier.fillMaxSize()) {
                // Preview
                Box(Modifier.weight(1f).fillMaxWidth()) {
                    CameraPreview(
                        context = context,
                        lifecycleOwner = lifecycleOwner,
                        imageCapture = imageCapture,
                    )
                    // Top bar
                    Row(
                        Modifier.fillMaxWidth().padding(8.dp),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Surface(
                            shape = RoundedCornerShape(16.dp),
                            color = Color.Black.copy(alpha = 0.55f),
                        ) {
                            Row(
                                Modifier.padding(horizontal = 10.dp, vertical = 6.dp),
                                verticalAlignment = Alignment.CenterVertically,
                            ) {
                                Box(
                                    Modifier.size(8.dp).clip(CircleShape)
                                        .background(if (capturing) Color(0xFF34C759) else Color.Gray)
                                )
                                Spacer(Modifier.width(6.dp))
                                Text(
                                    if (capturing) "Looking…" else "Paused",
                                    color = Color.White,
                                    fontSize = 12.sp,
                                )
                            }
                        }
                        IconButton(onClick = onDismiss) {
                            Icon(Icons.Default.Close, "Close", tint = Color.White)
                        }
                    }
                    cameraError?.let {
                        Text(
                            it,
                            color = Color(0xFFFF6B6B),
                            fontSize = 12.sp,
                            modifier = Modifier.align(Alignment.Center).padding(16.dp),
                        )
                    }
                }

                // Captured frames
                if (frames.isNotEmpty()) {
                    Row(
                        Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp),
                        horizontalArrangement = Arrangement.spacedBy(8.dp),
                    ) {
                        frames.forEach { f ->
                            AsyncImage(
                                model = Api.fileUrl(f.url),
                                contentDescription = f.filename,
                                modifier = Modifier
                                    .size(56.dp)
                                    .clip(RoundedCornerShape(8.dp)),
                            )
                        }
                    }
                }

                // Question + actions
                Column(Modifier.padding(12.dp)) {
                    OutlinedTextField(
                        value = question,
                        onValueChange = { question = it },
                        modifier = Modifier.fillMaxWidth(),
                        placeholder = { Text("Ask about what the camera sees…") },
                        singleLine = true,
                    )
                    Spacer(Modifier.height(8.dp))
                    Row(
                        Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.spacedBy(8.dp),
                    ) {
                        OutlinedButton(
                            onClick = {
                                capturing = !capturing
                            },
                            modifier = Modifier.weight(1f),
                        ) {
                            Icon(
                                Icons.Default.PhotoCamera,
                                null,
                                modifier = Modifier.size(16.dp),
                            )
                            Spacer(Modifier.width(4.dp))
                            Text(if (capturing) "Pause" else "Resume", fontSize = 13.sp)
                        }
                        Button(
                            enabled = frames.isNotEmpty(),
                            onClick = {
                                val latest = frames.last()
                                onAsk(question.trim().ifBlank { "What do you see?" }, latest)
                            },
                            modifier = Modifier.weight(1f),
                        ) {
                            Text("Ask AI", fontSize = 13.sp, maxLines = 1, overflow = TextOverflow.Ellipsis)
                        }
                        OutlinedButton(
                            enabled = frames.isNotEmpty(),
                            onClick = { onAttach(frames) },
                        ) {
                            Text("Attach", fontSize = 13.sp)
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun CameraPreview(
    context: Context,
    lifecycleOwner: androidx.lifecycle.LifecycleOwner,
    imageCapture: androidx.compose.runtime.MutableState<ImageCapture?>,
) {
    var bindError by remember { mutableStateOf<String?>(null) }
    var bound by remember { mutableStateOf(false) }
    AndroidView(
        modifier = Modifier.fillMaxSize(),
        factory = { ctx ->
            PreviewView(ctx).apply {
                scaleType = PreviewView.ScaleType.FILL_CENTER
            }
        },
        update = { view ->
            if (bound) return@AndroidView
            bound = true
            val provider = ProcessCameraProvider.getInstance(context)
            provider.addListener(
                {
                    try {
                        val cameraProvider = provider.get()
                        val preview = Preview.Builder().build().also {
                            it.setSurfaceProvider(view.surfaceProvider)
                        }
                        val capture = imageCapture.value ?: ImageCapture.Builder().build().also {
                            imageCapture.value = it
                        }
                        cameraProvider.unbindAll()
                        cameraProvider.bindToLifecycle(
                            lifecycleOwner,
                            CameraSelector.DEFAULT_BACK_CAMERA,
                            preview,
                            capture,
                        )
                    } catch (e: Exception) {
                        bindError = e.message
                    }
                },
                ContextCompat.getMainExecutor(context),
            )
        },
    )
}

private fun captureFrame(
    scope: CoroutineScope,
    context: Context,
    imageCapture: ImageCapture?,
    onResult: (UploadOut?) -> Unit,
) {
    val capture = imageCapture ?: return
    val file = File(context.cacheDir, "look_${System.currentTimeMillis()}.jpg")
    val options = ImageCapture.OutputFileOptions.Builder(file).build()
    capture.takePicture(
        options,
        ContextCompat.getMainExecutor(context),
        object : ImageCapture.OnImageSavedCallback {
            override fun onImageSaved(output: ImageCapture.OutputFileResults) {
                scope.launch {
                    val up = withContext(Dispatchers.IO) {
                        try {
                            val bytes = file.readBytes()
                            Api.upload(bytes, file.name, "image/jpeg")
                        } catch (_: Exception) {
                            null
                        } finally {
                            file.delete()
                        }
                    }
                    onResult(up)
                }
            }

            override fun onError(exception: ImageCaptureException) {
                file.delete()
                onResult(null)
            }
        },
    )
}
