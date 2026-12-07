# Geenii in a Box

Run geenii in a Docker container. The image `fmlabs/geenii` contains the
`geenii` binary plus `bash`, `git`, `curl`, Node.js (`npm`, `pnpm`), `uv` and
the Docker CLI, so agents, skills and MCP servers can use these tools.

## The image

- Working directory: `/workspace`. geenii uses it as `GEENII_WORKING_DIR`, so
  a project `.geenii` folder goes to `/workspace/.geenii`.
- User: `geenii` (UID/GID `33311`), home directory `/home/geenii`. The
  user-global folder is `/home/geenii/.geenii`; logs, caches and agent memory
  go to `/home/geenii/.cache/geenii` (`GEENII_CACHE_DIR`).
- The image has no entrypoint, and its default command is `geenii --help`.
  Put the `geenii` command you want to run after the image name:
  `docker run … fmlabs/geenii:latest geenii agent "Hello"`.

## Folder layout

Put your agents, skills and settings in a `.geenii` folder and mount it into
the container:

```text
working-directory/
├── .geenii/
│   ├── agents/              # Agent definitions (one .md file per agent)
│   │   └── email.md
│   ├── skills/              # Skill definitions (one directory per skill)
│   │   └── my_skill/
│   │       ├── SKILL.md     # Skill metadata and instructions
│   │       └── scripts/     # Optional scripts used by the skill
│   │           └── script.py
│   ├── .env                 # Environment variables (API keys, etc.)
│   ├── settings.json        # User settings (theme, language, skill_dirs, etc.)
│   └── mcp.json             # MCP server configurations
```

geenii reads the `.geenii` folder in the working directory (`/workspace`) and
the user-global one (`/home/geenii/.geenii`). Settings and definitions from
both are merged; the working directory wins. Some files are read only from the
user-global folder: `settings.json` and the daemon's `scheduler.json` and
`services.json`. Mount them into `/home/geenii/.geenii`. Agent mail, worker
status files and shared files are written there too, so don't mount that
folder read-only if you use [workers](workers.md). See the
[`.geenii/` directory](configuration.md#the-geenii-directory) for details.

## Running the container

```bash
# Pull the latest image
docker pull docker.io/fmlabs/geenii:latest

# Show the help (the image's default command)
docker run -it --rm fmlabs/geenii:latest

# Mount the current directory as the workspace, including its .geenii folder
cd working-directory
docker run -it --rm --name geenii \
  -v "$(pwd)":/workspace \
  fmlabs/geenii:latest \
  geenii agent "Who are you?"

# Also use your user-global ~/.geenii folder (read-only: no workers)
docker run -it --rm --name geenii \
  -v "$(pwd)":/workspace \
  -v "${HOME}/.geenii":/home/geenii/.geenii:ro \
  fmlabs/geenii:latest \
  geenii agents list
```

Add `:ro` to a mount to make it read-only for geenii and its agents.

### Keeping logs and memory

Without a mount for `/home/geenii/.cache/geenii`, logs, usage statistics and
agent memory are lost when the container stops. Use a Docker volume to keep
them:

```bash
docker volume create geenii_cache
docker run -it --rm --name geenii \
  -v "$(pwd)":/workspace \
  -v geenii_cache:/home/geenii/.cache/geenii \
  fmlabs/geenii:latest \
  geenii agent "What did we talk about last time?"
```

Files in a bind mount are created as UID `33311`. If the container can't write
to a host folder, give that user write access, or use a Docker volume.

### Shell alias

Create an alias in your shell configuration file (e.g. `.bashrc` or `.zshrc`)
to run the containerized `geenii` from anywhere:

```bash
alias xgeenii='docker run -it --rm -v "$(pwd)":/workspace -v "${HOME}/.geenii":/home/geenii/.geenii:ro -v geenii_cache:/home/geenii/.cache/geenii fmlabs/geenii:latest geenii'
alias xgeenii-update='docker pull docker.io/fmlabs/geenii:latest'

xgeenii-update
xgeenii --help
xgeenii agent "Summarize the README in this folder"
```

## Example: Ollama on the host

To use an Ollama server that runs on the host machine, point `OLLAMA_HOST` at
the host:

```bash
docker run -it --rm --name geenii \
  -v "$(pwd)":/workspace \
  -e OLLAMA_HOST=http://host.docker.internal:11434 \
  --add-host=host.docker.internal:host-gateway \
  fmlabs/geenii:latest \
  geenii agent --model "ollama:qwen3:8b" "Who are you?"
```

For Ollama Cloud or a remote provider, pass its API key instead, for example
`-e OLLAMA_API_KEY=…`, `-e OPENAI_API_KEY=…` or `-e ANTHROPIC_API_KEY=…`.
