from setuptools import setup, find_packages

setup(    
    name="keycase-agent-sdk",
    version="0.2.0b8",
    packages=find_packages(),
    include_package_data=True,
    install_requires=[
        "requests>=2.31.0",
        "websocket-client>=1.7.0",
    ],
    extras_require={"discovery": ["playwright>=1.49"]},
    author="Apo",
    description="Python SDK for Keycase Agent execution and keyword integration",
    entry_points={
        "console_scripts": [
            "keycase-agent=keycase_agent.__init__:start_agent",
            "keycase-discover=keycase_agent.discovery.cli:main",
        ]
    },
    python_requires=">=3.10",
)
