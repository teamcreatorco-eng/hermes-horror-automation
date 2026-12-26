"""Centralized UI selectors for Flow, Vibes, Muse, Google AI Studio, and ElevenLabs."""

FLOW_URL = "https://flow.google.com/"
VIBES_URL = "https://vibes.ai/"
MUSE_URL = "https://muse.ai/"
MUSE_NEW_CHAT_URL = "https://muse.ai/thread/new"
MUSE_LIBRARY_VIDEO_URL = "https://muse.ai/library/media?view=video"
AI_STUDIO_SPEECH_URL = "https://aistudio.google.com/generate-speech"
ELEVENLABS_URL = "https://elevenlabs.io/app/speech-synthesis/text-to-speech"
CHATGPT_URL = "https://chatgpt.com/"

FLOW = {
    "projects_tab": [
        "button[role='tab']:has-text('Projects')",
        "[role='tab']:has-text('Projects')",
        "button:has-text('Projects')",
    ],
    "home_signed_in_markers": [
        "button[role='tab']:has-text('Projects')",
        "[role='tab']:has-text('Quick flows')",
        "[role='textbox'][aria-label='Create an ad, short film, moodboard']",
        "a[aria-label^='Google Account:']",
        "a[aria-label*='Google Account' i]",
    ],
    "login_wall_markers": [
        "input[type='email']",
        "button:has-text('Sign in')",
        "a:has-text('Sign in')",
    ],
    "new_project": [
        "button:has-text('New project')",
        "[role='button']:has-text('New project')",
    ],
    "project_title_input": [
        "input[aria-label='Editable text']",
        "textarea[aria-label='Editable text']",
        "[role='textbox'][aria-label='Editable text']",
    ],
    "prompt_input": [
        "[role='textbox'][aria-label='What do you want to create?']",
        "textarea[aria-label='What do you want to create?']",
        "[contenteditable='true'][aria-label='What do you want to create?']",
        "[role='textbox'][aria-label=\"What's next?\"]",
        "textarea[aria-label=\"What's next?\"]",
        "[contenteditable='true'][aria-label=\"What's next?\"]",
        "[role='textbox'][aria-label='What do you want to change?']",
    ],
    "settings_trigger": [
        "button[aria-label='Settings trigger']",
        "button:has-text('Nano Banana')",
    ],
    "mode_image": [
        "button[role='radio']:has-text('Image')",
        "[role='radio']:has-text('Image')",
    ],
    "settings_model_trigger": [
        "button[aria-label='Select model family']",
        "[role='button'][aria-label='Select model family']",
    ],
    "model_nano_banana_2_1": [
        "[role='menuitemradio']:has-text('Nano Banana 2.1')",
        "button[role='menuitemradio']:has-text('Nano Banana 2.1')",
        "button[role='radio']:has-text('Nano Banana 2.1')",
        "[role='radio']:has-text('Nano Banana 2.1')",
        "mat-radio-button:has-text('Nano Banana 2.1')",
        "label:has-text('Nano Banana 2.1')",
        "[role='option']:has-text('Nano Banana 2.1')",
        "[role='menuitem']:has-text('Nano Banana 2.1')",
        "[class*='option' i]:has-text('Nano Banana 2.1')",
        "button:has-text('Nano Banana 2.1')",
        "[role='button']:has-text('Nano Banana 2.1')",
    ],
    "aspect_ratio_trigger": [
        "button[aria-label^='Aspect ratio']",
        "[role='button'][aria-label^='Aspect ratio']",
    ],
    "aspect_16x9": [
        "[role='menuitemradio']:has-text('16:9')",
        "button[role='menuitemradio']:has-text('16:9')",
        "button[role='radio']:has-text('16:9')",
        "[role='radio']:has-text('16:9')",
        "[role='option']:has-text('16:9')",
        "[role='menuitem']:has-text('16:9')",
        "button:has-text('16:9')",
        "text=16:9",
    ],
    "count_x1": [
        "button[role='radio']:has-text('x1')",
        "[role='radio']:has-text('x1')",
        "button[role='radio']:has-text('×1')",
        "[role='option']:has-text('x1')",
        "[role='menuitem']:has-text('x1')",
        "button:has-text('x1')",
        "button:has-text('×1')",
    ],
    "start_generation": [
        "button[aria-label='Start generation']",
        "button[type='submit']:has-text('Start generation')",
        "button:has-text('Start generation')",
    ],
    "add_ingredients": [
        "button[aria-label='Add ingredients to the prompt box']",
        "button:has-text('Add ingredients')",
    ],
    "asset_list": [
        "[aria-label='Asset list']",
        "[role='listbox']",
    ],
    "asset_options": [
        "[aria-label='Asset list'] [role='option']",
        "[role='listbox'] [role='option']",
        "[role='option']",
    ],
    "confirm_add_to_prompt": [
        "button:has-text('Add to prompt'):not([role='menuitem'])",
        "[role='button']:has-text('Add to prompt'):not([role='menuitem'])",
    ],
    "ingredient_chips": [
        "button[aria-label='Ingredient']",
        "[aria-label='Ingredient']",
        "[data-testid*='ingredient']",
    ],
    "tile_container": [
        "FLOW-GRID-TILE-CONTAINER",
        "[role='group']:has(img[data-media-id])",
    ],
    "tile_image": [
        "img[data-media-id]",
        "img[alt=\"Tile displaying a user's image\"][data-media-id]",
    ],
    "asset_search": [
        "input[aria-label='Search assets']",
        "input[placeholder='Search assets']",
    ],
    "more_options": [
        "button[aria-label='More options']",
        "button:has-text('more_vert')",
    ],
    "menu_rename": [
        "[role='menuitem']:has-text('Rename')",
    ],
    "menu_add_to_prompt": [
        "[role='menuitem']:has-text('Add to prompt')",
    ],
    "rename_input": [
        "input.editable-text-input.editing",
        "input[aria-label='Editable text']",
        "[role='dialog'] input[type='text']",
        "input[aria-label*='name' i]",
        "input[placeholder*='name' i]",
    ],
    "read_only_image": [
        "img[alt='Read-only image view']",
        "[role='img'][aria-label='Read-only image view']",
        "[role='region'][aria-label='History'] img",
        "img.image.clickable",
        "img[alt=\"Tile displaying a user's image\"]",
        "canvas",
    ],
    "download_media": [
        "button[aria-label='Download media']",
        "button:has-text('Download media')",
    ],
    "download_2k": [
        "[role='menuitem']:has-text('2K')",
        "button[role='menuitem']:has-text('2K')",
        "text=/\\b2K\\b/i",
    ],
    "download_1k_original": [
        "[role='menuitem']:has-text('Original size')",
        "[role='menuitem']:has-text('Original size (1K)')",
        "[role='menuitem']:has-text('Original size (2K)')",
        "[role='menuitem']:has-text('1K Original size')",
        "[role='menuitem']:has-text('1K')",
        "text=1K Original size",
    ],
    "finished_editing": [
        "button[aria-label='Finished editing']",
        "button:has-text('Finished editing')",
        "button:has-text('Done')",
    ],
    "approve_button": [
        "button:has-text('Approve')",
    ],
    "agent_toggle": [
        "button[aria-label='Flow agent']",
        "button[aria-label*='Flow agent' i]",
        "[role='button'][aria-label*='Flow agent' i]",
        "button[aria-label*='agent' i]",
        "button:has-text('Flow agent')",
        "[role='button']:has-text('Flow agent')",
        "button.agent-action-button",
    ],
    "use_side_panel": [
        "button[aria-label='Use side panel']",
        "button[aria-label*='side panel' i]",
        "button:has-text('Use side panel')",
        "[role='menuitem']:has-text('Use side panel')",
        "[role='button']:has-text('Use side panel')",
        "[role='menuitem']:has-text('side panel')",
        "button:has-text('Side panel')",
        "[role='menuitem']:has-text('Side panel')",
    ],
    "agent_settings_button": [
        "button[aria-label='Agent settings']",
    ],
    "agent_image_defaults": [
        "button:has-text('Image defaults')",
    ],
    "agent_confirm_never": [
        "button[role='radio']:has-text('Never')",
    ],
    "agent_back": [
        "button[aria-label='Back']",
    ],
    "agent_panel_close": [
        "button[aria-label='Close']:has-text('right_panel_close')",
        "button[aria-label='Close']",
    ],
    "agent_prompt_input": [
        "aside [role='textbox']",
        "aside textarea",
        "aside [contenteditable='true']",
        "[class*='side-panel' i] [role='textbox']",
        "[class*='side-panel' i] textarea",
        "[class*='side-panel' i] [contenteditable='true']",
        "[class*='agent' i] [role='textbox']",
        "[class*='agent' i] textarea",
        "[class*='agent' i] [contenteditable='true']",
        "[role='textbox'][aria-label='What do you want to create?']",
        "[role='textbox'][aria-label=\"What's next?\"]",
        "[role='textbox'][aria-label*='Ask' i]",
        "textarea[placeholder*='Ask' i]",
        "textarea[placeholder*='Describe' i]",
        "textarea[aria-label='What do you want to create?']",
        "textarea[aria-label=\"What's next?\"]",
        "[contenteditable='true'][aria-label='What do you want to create?']",
        "[contenteditable='true'][aria-label=\"What's next?\"]",
    ],
    "agent_send": [
        "aside button[aria-label*='Send' i]",
        "aside button[aria-label='Start generation']",
        "aside button[aria-label*='Submit' i]",
        "aside button[type='submit']",
        "aside button:has-text('arrow_upward')",
        "aside button:has-text('send')",
        "[class*='side-panel' i] button[aria-label*='Send' i]",
        "[class*='side-panel' i] button[aria-label='Start generation']",
        "[class*='side-panel' i] button[type='submit']",
        "[class*='side-panel' i] button:has-text('arrow_upward')",
        "[class*='agent' i] button[aria-label*='Send' i]",
        "[class*='agent' i] button[aria-label='Start generation']",
        "[class*='agent' i] button[type='submit']",
        "button[aria-label='Start generation']",
        "button[aria-label*='Send' i]",
        "button:has-text('Start generation')",
    ],
    "side_panel_open_marker": [
        "button[aria-label='Close']:has-text('right_panel_close')",
        "button[aria-label='Open session history']",
    ],
    "agent_add_new": [
        "button:has-text('Add new')",
    ],
    "download_project": [
        "button[role='menuitem']:has-text('Download project')",
        "[role='menuitem']:has-text('Download project')",
    ],
    "download_project_confirm": [
        "[role='dialog'] button:has-text('Download')",
        ".cdk-overlay-pane button:has-text('Download')",
        "button[type='submit']:has-text('Download')",
    ],
}

CHATGPT = {
    "prompt_input": [
        "[role='textbox'][aria-label='Ask ChatGPT']",
        "div[contenteditable='true'][aria-label='Ask ChatGPT']",
        "form[data-chatgpt-composer] [data-composer-markdown][contenteditable='true']",
        "form[data-chatgpt-composer] div.ProseMirror[contenteditable='true']",
        "#prompt-textarea",
        "div#prompt-textarea[contenteditable='true']",
        "div.ProseMirror[contenteditable='true']:not([aria-label='Start writing'])",
        "[role='textbox'][aria-label*='ChatGPT' i]",
        "textarea[placeholder*='Ask ChatGPT']",
    ],
    "send_button": [
        "button[data-testid='send-button']",
        "button[aria-label='Send prompt']",
        "button[aria-label='Send']",
        "form button[type='submit']",
        "button[type='submit']",
    ],
    "stop_button": [
        "button[data-testid='stop-button']",
        "button[aria-label*='Stop streaming' i]",
        "button[aria-label*='Stop generating' i]",
        "form button[aria-label*='Stop' i]",
        "button:has-text('Stop streaming')",
        "button:has-text('Stop generating')",
    ],
    "continue_generating": [
        "button:has-text('Continue generating')",
        "button[aria-label*='Continue generating' i]",
    ],
    "assistant_turns": [
        "[data-markdown-text-style='assistant-message']",
        "[data-message-author-role='assistant']",
        "[data-dil-response]",
    ],
    "login_button": [
        "button[data-testid='login-button']",
        "button:has-text('Log in')",
        "a:has-text('Log in')",
    ],
    "new_chat": [
        "a[data-testid='create-new-chat-button']",
        "button[aria-label='New chat']",
    ],
}

VIBES = {
    "log_in": [
        "button:has-text('Log in')",
        "button:has-text('Log In')",
        "a:has-text('Log in')",
        "a:has-text('Log In')",
    ],
    "create_new": [
        "button:has-text('Create new')",
        "a:has-text('Create new')",
        "[role='button']:has-text('Create new')",
    ],
    "advanced": [
        "button:has-text('Advanced')",
        "[role='button']:has-text('Advanced')",
    ],
    "resolution_720p": [
        "[role='option']:has-text('720p')",
        "[role='menuitem']:has-text('720p')",
        "button:has-text('720p')",
        "text=720p",
    ],
    "start_end_frame": [
        "button:has-text('Start, end frame')",
        "[role='button']:has-text('Start, end frame')",
    ],
    "add_start_frame": [
        "button:has-text('Add start frame')",
        "[role='button']:has-text('Add start frame')",
    ],
    "add_end_frame": [
        "button:has-text('Add end frame')",
        "[role='button']:has-text('Add end frame')",
    ],
    "remove_start_frame": [
        "button[aria-label='Remove start frame']",
        "[aria-label*='Remove start frame' i]",
    ],
    "remove_end_frame": [
        "button[aria-label='Remove end frame']",
        "[aria-label*='Remove end frame' i]",
    ],
    "upload_button": [
        "[role='dialog'] button:has-text('Upload')",
        "button:has-text('Upload')",
        "[role='menuitem']:has-text('Upload')",
        "text=Upload",
    ],
    "file_input": [
        "input[type='file']",
    ],
    "add_to_video": [
        "button:has-text('Add to video')",
        "[role='button']:has-text('Add to video')",
    ],
    "start_frame_preview": [
        "img[alt='Start frame']",
        "[aria-label*='Start frame' i] img",
        "button:has-text('Start frame') img",
    ],
    "end_frame_preview": [
        "img[alt='End frame']",
        "[aria-label*='End frame' i] img",
        "button:has-text('End frame') img",
    ],
    "prompt_input": [
        "textarea[placeholder*='Describe a video']",
        "input[placeholder*='Describe a video']",
        "[aria-label*='Describe a video']",
        "[role='textbox'][aria-label*='Describe a video']",
        "[contenteditable='true']",
    ],
    "generate": [
        "button[aria-label='Generate']",
        "button:has-text('Generate')",
        "[role='button']:has-text('Generate')",
    ],
    "take_links": [
        "a[href*='/content/']",
        "a[href*='content-']",
    ],
    "take_cards": [
        "[data-analytics-media-id*='-content-']",
        "div[role='button'][data-analytics-media-id]",
    ],
    "video_player": [
        "video",
    ],
    "download": [
        "button[aria-label='Download']",
        "button:has-text('Download')",
        "a[download]",
        "[aria-label*='Download' i]",
    ],
}

MUSE = {
    "login_indicator": [
        "button:has-text('Log in')",
        "button:has-text('Sign up')",
        "text=Sign up with your Meta Account",
    ],
    "access_gate": [
        "button:has-text('Join waitlist')",
        "text=Join the waitlist for Muse",
    ],
    "chat_switcher": [
        "button[data-testid='hatch-chat-switcher-trigger']",
        "button:has-text('Chats')",
    ],
    "new_side_chat": [
        "button:has-text('New side chat')",
        "a[href='/thread/new']",
    ],
    "nav_chat": [
        "a[data-testid='hatch-nav-chat']",
        "a[aria-label='Chat']",
    ],
    "nav_library": [
        "[data-testid='hatch-nav-system-item-6c696272617279']",
        "[aria-label='Library']",
    ],
    "library_videos_link": [
        "a[href='/library/media?view=video']",
        "button:has-text('Videos')",
    ],
    "create_video_button": [
        "button:has-text('Create a video')",
        "button[aria-label='Create a video']",
    ],
    "file_input": [
        "input[type='file']",
    ],
    "attach_button": [
        "button[aria-label='Attach file']",
    ],
    "attachment_remove": [
        "button[aria-label='Remove attachment']",
    ],
    "prompt_input": [
        "textarea[aria-label='Message']",
        "textarea[placeholder='Message']",
        "[role='textbox'][aria-label='Message']",
    ],
    "send_button": [
        "button[aria-label='Send']",
        "button[type='submit']",
    ],
    "stop_button": [
        "button[aria-label='Stop task']",
        "button[aria-label='Stop']",
    ],
    "video_wrapper": [
        "[data-hatch-video-wrapper='true']",
        "[role='button'][aria-label*='animated video' i]",
    ],
    "download_button": [
        "a[download]",
        "button[aria-label*='Download' i]",
        "a[aria-label*='Download' i]",
        "[role='menuitem']:has-text('Download')",
        "button:has-text('Download')",
    ],
    "more_options": [
        "button[aria-label='More options']",
    ],
    "save_menu_item": [
        "[role='menuitem']:has-text('Save')",
    ],
}

AI_STUDIO = {
    "create_dialog": [
        "mat-card[data-testid='create-new-dialog-card']",
        "mat-card[role='button']:has-text('Create new dialog')",
        "button:has-text('Create new dialog')",
    ],
    "single_speaker": [
        "button:has-text('Single-speaker audio')",
        "[role='radio']:has-text('Single-speaker')",
        "button:has-text('Single-speaker')",
    ],
    "speaker_button": [
        "button:has-text('Speaker 1')",
        "button[aria-label*='Speaker' i]",
        "button[aria-label='Open voice settings']",
        "[role='combobox'][aria-label*='voice' i]",
    ],
    "voice_search": [
        "input[aria-label='Search voices']",
        "input[placeholder*='Search voices' i]",
        "input[placeholder*='2,000+ voices' i]",
        "input[aria-label*='Search voices' i]",
    ],
    "voice_options": [
        "[role='option']",
        "[role='menuitem']",
        "button[data-voice]",
        ".cdk-overlay-pane button[aria-label]",
    ],
    "voice_panel_close": [
        "button[aria-label='Close panel']",
        "button[aria-label='Close']",
        "button:has-text('Done')",
    ],
    "style_trigger": [
        "button[aria-label='Style']",
        "button:has-text('Style')",
    ],
    "style_input": [
        "textarea[aria-label='Describe the voice style']",
        "textarea[aria-label*='Style instructions' i]",
        "textarea[placeholder*='Style instructions' i]",
        "[role='textbox'][aria-label*='Style instructions' i]",
        "[aria-label*='voice direction' i]",
    ],
    "text_input": [
        "textarea[aria-label*='Speech block text' i]",
        "textarea[aria-label='Text']",
        "textarea[placeholder*='Enter' i]",
        "[role='textbox'][aria-label='Text']",
    ],
    "run_button": [
        "button:has-text('Run')",
        "button[aria-label='Run']",
        "button:has-text('Generate speech')",
    ],
    "audio_element": [
        "audio",
    ],
    "download_button": [
        "button[aria-label*='Download' i]",
        "button:has-text('Download')",
    ],
}

ELEVENLABS = {
    "tts_nav": [
        "a[href*='text-to-speech']",
        "a:has-text('Text to Speech')",
        "button:has-text('Text to Speech')",
    ],
    "cookie_reject": [
        "button:has-text('Reject')",
        "button:has-text('Reject all')",
    ],
    "modal_close": [
        "[role='dialog'] button[aria-label*='Close' i]",
        "[role='dialog'] button:has-text('Dismiss')",
        "[role='dialog'] button:has-text('Skip')",
        "[role='dialog'] button:has-text('Got it')",
        "[role='dialog'] button:has-text('Close')",
        "button[aria-label='Close modal']",
        "button[aria-label='Close dialog']",
    ],
    "text_input": [
        "textarea[aria-label*='text' i]",
        "textarea[placeholder*='type' i]",
        "textarea[placeholder*='start typing' i]",
        "textarea",
        ".ProseMirror[contenteditable='true']",
        "[contenteditable='true'][role='textbox']",
        "[contenteditable='true']",
        "[role='textbox']",
    ],
    "voice_button": [
        "button[aria-label*='voice' i]",
        "[data-testid*='voice-selector']",
    ],
    "generate": [
        "button:has-text('Generate speech')",
        "button[aria-label*='Generate speech' i]",
        "button:has-text('Generate')",
    ],
    "download_button": [
        "button[aria-label*='Download' i]",
        "a[download]",
        "button:has-text('Download')",
    ],
}
