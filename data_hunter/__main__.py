import uvicorn

if __name__ == "__main__":
    uvicorn.run("data_hunter.api.app:app", host="0.0.0.0", port=8765, reload=True)
