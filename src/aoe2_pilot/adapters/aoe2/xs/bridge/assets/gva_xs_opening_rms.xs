void main() {
    if (xsUnsyncGetLocalPlayerId() == 1) {
        openingInitialize();
        xsEnableRule("gvaOpeningPoll");
    }
}

rule gvaOpeningPoll
inactive
minInterval 1
maxInterval 1
{
    openingPoll();
}
