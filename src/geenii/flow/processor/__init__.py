# importing the modules registers the built-in processor types
from geenii.flow.processor import (  # noqa: F401
    agent,
    echo,
    execute_command,
    execute_pm_command,
    execute_script,
    http_request,
    interaction,
    llm,
    mcp,
    read_file,
    service_call,
    subflow,
    tool,
    transform,
    write_file,
)
