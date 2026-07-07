from setuptools import setup, find_packages

setup(
    name="darkdm",
    version="1.0.0",
    description="Fast HLS downloader CLI",
    author="dark",
    python_requires=">=3.9",
    packages=find_packages(),
    install_requires=[
        "aiohttp>=3.9.0",
        "aiofiles>=23.2.0",
        "tqdm>=4.66.0",
        "websockets>=12.0",
    ],
    entry_points={
        "console_scripts": [
            "darkdm-py=darkdm.cli:main",
        ],
    },
    classifiers=[
        "Programming Language :: Python :: 3",
        "License :: OSI Approved :: MIT License",
        "Operating System :: POSIX :: Linux",
    ],
)
