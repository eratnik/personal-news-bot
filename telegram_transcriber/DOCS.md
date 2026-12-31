# Telegram Transcriber

1. Install and start the official Whisper app. Select small-int8 and ru.
2. Install Telegram Transcriber from this repository.
3. Enter bot_token in Configuration. It stays in Home Assistant app configuration.
4. Enter allowed_user_ids as a list of numeric Telegram user IDs. An empty list disables startup.
5. Keep whisper_host core-whisper and port 10300.
6. Start the app and forward a voice message in a private chat with your bot.

Dedicated bot required: do not connect the same bot to another polling consumer or webhook.
No external ports or Home Assistant API permissions are required.
Audio is downloaded from Telegram, converted by FFmpeg and transcribed by your local Whisper.
Temporary audio is deleted after processing. Transcripts are sent to Telegram.
The default maximum duration is 300 seconds; download limit is 20 MB.
Long transcripts are sent in several replies. Errors are reported in Telegram and sanitized logs.

Bot credentials are included in app backups: protect your Home Assistant backups.
Requests run sequentially. A container restart during processing can cause the current message to be processed again.
If Telegram delivery fails, forward the recording again after connectivity recovers.
Models and Whisper are managed independently of this app.

## Оформление текста (1.1.0)

После Whisper приложение может обращаться к локальной Ollama для расстановки
пунктуации, прямой речи и абзацев. format_text включает эту обработку.
По умолчанию используются http://76e18fb5-ollama:11434 и qwen3.5:9b.
Для другого хоста измените ollama_url. formatting_timeout ограничивает ожидание
для всех частей одной расшифровки. Рассуждение выключено, контекст 4096,
загруженная модель удерживается 10 минут. Это дополнительно занимает память Ollama.
Исходные слова, их порядок и числовые записи проверяются программно.
При изменении слов, неполном ответе или ошибке сохраняется исходный фрагмент.
Такой режим улучшает оформление, но не исправляет ошибки распознавания Whisper.
Принятая пунктуация всё равно может неточно передать интонацию или прямую речь.
В журнале выводится количество фрагментов, для которых оставлен исходный текст.
Длинные сообщения разделяются с предпочтением границ абзацев и предложений.
Качество ASR можно отдельно сравнить на одной записи с моделями medium-int8 и turbo.
Whisper использует CPU в текущей конфигурации; ускорение Ollama через Vulkan
не переносится автоматически на Whisper.

## Исправление оформления 1.1.1

Небольшие расхождения слов сопоставляются с исходником: оформление совпадающих участков сохраняется, исходные слова восстанавливаются. Сильно отличающийся ответ отклоняется. При отказе используется нормализация пробелов и разбиение на абзацы по предложениям. Ошибки распознавания слов остаются предметом настройки Whisper.
