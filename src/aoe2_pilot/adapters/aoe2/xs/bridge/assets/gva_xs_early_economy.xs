int earlyEconomyLastPoll = -1;

bool earlyEconomyVillager(int unit = -1) {
    return (openingOwnedUnit(unit) && xsGetUnitClass(unit) == cVillagerClass);
}

bool earlyEconomyMatch() {
    // The official AI include is shared. Bind this listener to the lesson's fixed starting objects.
    return (xsUnsyncGetLocalPlayerId() == 1 && xsGetPlayerCivilization(1) == 7 &&
            earlyEconomyVillager(2677) && earlyEconomyVillager(2678) && earlyEconomyVillager(2679) &&
            xsDoesUnitExist(2795) && xsGetUnitOwner(2795) == 0 && xsGetUnitClass(2795) == cTreeClass);
}

bool earlyEconomyOutboxAvailable() {
    if (xsOpenFile("PromiDE") == false) {
        return (true);
    }
    int magic = xsReadInt();
    int token = xsReadInt();
    xsCloseFile();
    return (magic == openingMagic && token > 0);
}

void earlyEconomyStartingHouse(int unit = -1, float x = 0.0, float y = 0.0) {
    if (openingOwnedUnit(unit) == false || xsGetUnitObjectId(unit) != openingHouse) {
        return;
    }
    vector point = xsGetUnitPosition(unit);
    if (xsVectorGetX(point) == x && xsVectorGetY(point) == y) {
        openingRememberFoundation(unit);
    }
}

void openingEarlyEconomyTick() {
    int seconds = xsGetGameTime();
    if (seconds <= earlyEconomyLastPoll) {
        return;
    }
    earlyEconomyLastPoll = seconds;
    if (requested < 0) {
        if (earlyEconomyMatch() == false || earlyEconomyOutboxAvailable() == false) {
            return;
        }
        openingCommandFile = "gva_xs_early_economy_command";
        openingViewFile = "gva_xs_early_economy_view";
        openingWritePlayer = 2;
        openingInitialize();
    }
    // This lesson's two starting foundations were omitted by the normal unit list until construction.
    earlyEconomyStartingHouse(4873, 76.0, 6.0);
    earlyEconomyStartingHouse(4874, 71.0, 12.0);
    openingPoll();
}
