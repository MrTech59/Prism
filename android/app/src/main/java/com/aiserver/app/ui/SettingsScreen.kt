package com.aiserver.app.ui

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.aiserver.app.data.Api
import com.aiserver.app.data.ServerSettingsIn
import kotlinx.coroutines.launch

/** Full-page server settings (admin): NIM key + model routing. */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun SettingsScreen(onBack: () -> Unit) {
    var loaded by remember { mutableStateOf(false) }
    var keySet by remember { mutableStateOf(false) }
    var apiKey by remember { mutableStateOf("") }
    var primary by remember { mutableStateOf("") }
    var secondary by remember { mutableStateOf("") }
    var models by remember { mutableStateOf<List<String>>(emptyList()) }
    var saving by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    var savedTick by remember { mutableStateOf(false) }
    var isAdmin by remember { mutableStateOf<Boolean?>(null) }
    val scope = rememberCoroutineScope()

    LaunchedEffect(Unit) {
        try {
            isAdmin = Api.me().role == "admin"
            if (isAdmin != true) { loaded = true; return@LaunchedEffect }
            val s = Api.getSettings()
            keySet = s.nim_key_set
            primary = s.primary_model
            secondary = s.secondary_model.orEmpty()
            models = Api.listAvailableModels().models
            loaded = true
        } catch (e: Exception) {
            error = e.message ?: "Failed to load settings"
        }
    }

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text("Settings") },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "Back")
                    }
                },
            )
        },
        bottomBar = {
            Surface(tonalElevation = 3.dp) {
                Row(
                    Modifier.fillMaxWidth().padding(16.dp),
                    horizontalArrangement = Arrangement.End,
                ) {
                    Button(
                        enabled = loaded && !saving,
                        onClick = {
                            scope.launch {
                                saving = true
                                error = null
                                try {
                                    Api.saveSettings(
                                        ServerSettingsIn(
                                            primary_model = primary,
                                            secondary_model = secondary,
                                            api_key = apiKey.ifBlank { null },
                                        )
                                    )
                                    if (apiKey.isNotBlank()) {
                                        keySet = true
                                        apiKey = ""
                                    }
                                    savedTick = true
                                } catch (e: Exception) {
                                    error = e.message ?: "Save failed"
                                } finally {
                                    saving = false
                                }
                            }
                        },
                    ) {
                        Text(if (saving) "Saving…" else if (savedTick) "Saved ✓" else "Save")
                    }
                }
            }
        },
    ) { padding ->
        Column(
            Modifier
                .fillMaxSize()
                .padding(padding)
                .verticalScroll(rememberScrollState())
                .padding(16.dp),
        ) {
            if (isAdmin == false) {
                Text(
                    "Server settings require an admin account.",
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
                return@Column
            }
            if (!loaded && error == null) {
                Text("Loading…", color = MaterialTheme.colorScheme.onSurfaceVariant)
                return@Column
            }
            error?.let {
                Text(it, color = MaterialTheme.colorScheme.error, fontSize = 13.sp)
                Spacer(Modifier.height(8.dp))
            }

            Text("NVIDIA API key", style = MaterialTheme.typography.labelLarge)
            OutlinedTextField(
                value = apiKey,
                onValueChange = { apiKey = it; savedTick = false },
                modifier = Modifier.fillMaxWidth(),
                singleLine = true,
                visualTransformation = PasswordVisualTransformation(),
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
                placeholder = { Text("Paste a new NIM API key") },
                supportingText = {
                    Text(
                        if (keySet) "Custom key is active — paste a new one to replace it"
                        else "Using the server's .env key",
                        fontSize = 11.sp,
                    )
                },
            )

            Spacer(Modifier.height(12.dp))
            ModelDropdown(
                label = "Primary model",
                options = models,
                selected = primary,
                onSelect = { primary = it; savedTick = false },
            )
            Spacer(Modifier.height(8.dp))
            ModelDropdown(
                label = "Fallback model",
                options = models,
                selected = secondary,
                includeNone = true,
                onSelect = { secondary = it; savedTick = false },
            )
            Text(
                "Used automatically if the primary fails mid-reply.",
                fontSize = 11.sp,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun ModelDropdown(
    label: String,
    options: List<String>,
    selected: String,
    onSelect: (String) -> Unit,
    includeNone: Boolean = false,
) {
    var expanded by remember { mutableStateOf(false) }
    ExposedDropdownMenuBox(expanded = expanded, onExpandedChange = { expanded = it }) {
        OutlinedTextField(
            value = selected.ifBlank { "None" },
            onValueChange = {},
            readOnly = true,
            modifier = Modifier.fillMaxWidth().menuAnchor(),
            label = { Text(label) },
            trailingIcon = { ExposedDropdownMenuDefaults.TrailingIcon(expanded = expanded) },
            textStyle = LocalTextStyle.current.copy(fontFamily = FontFamily.Monospace, fontSize = 12.sp),
            singleLine = true,
        )
        ExposedDropdownMenu(expanded = expanded, onDismissRequest = { expanded = false }) {
            if (includeNone) {
                DropdownMenuItem(
                    text = { Text("None") },
                    onClick = { onSelect(""); expanded = false },
                )
            }
            options.forEach { m ->
                DropdownMenuItem(
                    text = {
                        Text(
                            m,
                            fontFamily = FontFamily.Monospace,
                            fontSize = 12.sp,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                        )
                    },
                    onClick = { onSelect(m); expanded = false },
                )
            }
        }
    }
}
